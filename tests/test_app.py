from __future__ import annotations

import json
import os
import re
import tempfile
import unittest
from contextlib import chdir
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import patch

import pandas as pd

from firmaware.features import derive_features
from firmaware.rag.explain import Explanation
from firmaware.rag.gate import Assessment
from firmaware.rag.retrieval import Hit
from firmaware.schema import validate
from tests.test_schema import make_training_frame

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "app.py"

try:  # the page ships as the optional "app" extra
    from streamlit.testing.v1 import AppTest
except ImportError:  # pragma: no cover - exercised only without the extra
    AppTest = None


SCORING_ONLY_COLUMNS = [
    "deployment_outcome",
    "time_to_failure_hours",
    "rollback_required",
]

SWITCH_PATTERN = re.compile(
    r'class="(fa-switch(?: active)?)"><span class="fa-switch-label">([^<]+)<'
)

# Restated from the page's contract so the assertion is independent of app.py.
FLAG_RULES = {
    "Major Version Change": lambda r: r["major_version_changed"] > 0,
    "Core System Touched": lambda r: r["kernel_touched"] or r["bootloader_touched"],
    "Emergency / No Window": lambda r: (
        r["deployment_type"] == "EMERGENCY" and not r["maintenance_window"]
    ),
    "High CVSS (>= 7.0)": lambda r: r["max_cvss_score"] >= 7.0,
    "Protocol Mismatch": lambda r: r["protocol_mismatch_flag"] != 0,
    "High Network Stress (>= 0.70)": lambda r: r["network_stress_score"] >= 0.70,
    "Repeat Failure Device": lambda r: r["past_failure_count"] >= 1,
    "Tier 1 Device": lambda r: r["fleet_tier"] == "TIER_1",
    "High Criticality Site": lambda r: r["site_criticality"] == "HIGH",
}

CLEAR_ROW = {
    "current_firmware": "2.2.0",
    "target_firmware": "2.3.1",
    "kernel_touched": 0,
    "bootloader_touched": 0,
    "deployment_type": "STANDARD",
    "maintenance_window": 1,
    "max_cvss_score": 3.0,
    "protocol_mismatch_flag": 0,
    "network_stress_score": 0.10,
    "past_failure_count": 0,
    "fleet_tier": "TIER_3",
    "site_criticality": "LOW",
}

RAISED_ROW = {
    "current_firmware": "2.2.0",
    "target_firmware": "5.0.1",
    "kernel_touched": 1,
    "bootloader_touched": 1,
    "deployment_type": "EMERGENCY",
    "maintenance_window": 0,
    "max_cvss_score": 9.6,
    "protocol_mismatch_flag": 1,
    "network_stress_score": 0.95,
    "past_failure_count": 3,
    "fleet_tier": "TIER_1",
    "site_criticality": "HIGH",
}


def build_fixture(
    directory: Path,
    threshold: float = 0.4,
    run_threshold: float | str | list[float] | None = None,
    run_version: str | None = None,
    champion: bool = True,
) -> dict[str, str]:
    """Write the minimum score/artifact/input trio the page reads.

    `run_threshold` and `run_version` model the Azure shape, where the publish
    step records both on every scored row; `champion=False` models the Azure
    artifacts container, which is deliberately left empty because the model
    registry versions the run there.
    """
    upcoming = make_training_frame(12).drop(columns=SCORING_ONLY_COLUMNS)

    # Pin one all-clear and one all-raised row so the flag panel is exercised at
    # both extremes regardless of how the synthetic generator evolves.
    for column, value in CLEAR_ROW.items():
        upcoming.loc[0, column] = value
    for column, value in RAISED_ROW.items():
        upcoming.loc[1, column] = value

    upcoming_path = directory / "upcoming_deployments.csv"
    upcoming.to_csv(upcoming_path, index=False)

    featured = derive_features(validate(upcoming, "scoring"), "scoring")
    probabilities = [
        round(0.05 + (index * 0.07), 4) for index in range(len(featured))
    ]
    scores = pd.DataFrame(
        {
            "deployment_id": featured.index.astype(str),
            "risk_probability": probabilities,
            "risk_prediction": [
                "NO_GO" if value >= threshold else "GO" for value in probabilities
            ],
            "risk_band": [
                "HIGH"
                if value >= threshold
                else "MEDIUM"
                if value >= threshold / 2
                else "LOW"
                for value in probabilities
            ],
            "model_run": "run-under-test",
            "scored_at": "2026-07-31T00:00:00.000001Z",
        }
    )
    scores_path = directory / "scores.csv"
    if run_threshold is not None:
        scores["threshold"] = run_threshold
    if run_version is not None:
        scores["model_version"] = run_version
    scores.to_csv(scores_path, index=False)

    artifacts = directory / "artifacts"
    artifacts.mkdir(parents=True, exist_ok=True)
    if champion:
        (artifacts / "metadata.json").write_text(
            json.dumps({"threshold": threshold, "model_name": "xgboost"}),
            encoding="utf-8",
        )

    return {
        "FIRMAWARE_SCORES_URI": str(scores_path),
        "FIRMAWARE_DATA_URI": str(directory),
        "FIRMAWARE_ARTIFACTS_URI": str(artifacts),
    }


@unittest.skipIf(AppTest is None, "streamlit is not installed")
class AppTests(unittest.TestCase):
    def start(self, environment: dict[str, str]) -> AppTest:
        """Keep the environment patched for the whole test.

        Every AppTest interaction re-executes the script, and the page reads its
        URIs at import time, so the patch must outlive the first run.
        """
        self.enterContext(patch.dict(os.environ, environment, clear=False))
        return AppTest.from_file(str(APP), default_timeout=180).run()

    @staticmethod
    def picker(page: AppTest, label: str):
        """Select widgets by label; index shifts once the run selector appears."""
        return next(widget for widget in page.selectbox if widget.label == label)

    def test_a_file_with_appended_runs_shows_only_the_newest(self) -> None:
        """Local `predict` appends each run to one CSV; mixing them would put
        two scores on every deployment and show whichever came first."""
        with tempfile.TemporaryDirectory() as directory:
            environment = build_fixture(Path(directory))
            scores_path = Path(environment["FIRMAWARE_SCORES_URI"])
            first = pd.read_csv(scores_path)
            newer = first.assign(
                risk_probability=0.99,
                risk_prediction="NO_GO",
                risk_band="HIGH",
                scored_at="2026-10-21T00:00:00.000001Z",
            )
            pd.concat([first, newer]).to_csv(scores_path, index=False)

            page = self.start(environment)
            page.radio[0].set_value("Fleet Overview").run()
            self.assertEqual(page.exception, [])
            register = page.dataframe[0].value
            self.assertEqual(len(register), 12)
            self.assertTrue(register.astype(str).apply(lambda c: c.str.contains("NO_GO")).any(axis=None))
            self.assertFalse(register.astype(str).apply(lambda c: c.str.fullmatch("GO")).any(axis=None))

    def test_without_the_evidence_layer_the_inspector_is_unchanged(self) -> None:
        """The hosted pages ship no corpus and no torch: no RAG section, no button."""
        with tempfile.TemporaryDirectory() as directory:
            environment = build_fixture(Path(directory))
            environment["FIRMAWARE_CORPUS_DIR"] = str(Path(directory) / "no-corpus")
            page = self.start(environment)
            deployment = next(
                option
                for option in self.picker(page, "Select a deployment").options
                if str(option).startswith("deployment-")
            )
            self.picker(page, "Select a deployment").set_value(deployment).run()
            self.assertEqual(page.exception, [])
            rendered = " ".join(str(block.value) for block in page.markdown)
            self.assertNotIn("Historical Evidence", rendered)
            self.assertEqual([b for b in page.button if "evidence" in b.label.lower()], [])

    def test_withheld_prose_leaves_trusted_facts_and_complete_policy_visible(self) -> None:
        exception = "Exception: the site operator can authorize deferral."
        policy = "Review the maintenance record before deployment.\n" * 15 + exception
        hit = Hit({"doc_id": "FG-DOC-008", "document_type": "Policy", "chunk_kind": "rule",
                   "text": policy}, 1.0, "policy")
        result = Explanation(
            "deployment-0001", Assessment("concern_found"), {"policy": [hit]},
            "Max CVSS: 9.6 (the highest among its CVEs, not an average)",
            withheld="used policy or obligation language outside a retrieved policy quote",
            rejected_text="Invented senior-engineer sign-off.",
        )
        with tempfile.TemporaryDirectory() as directory:
            corpus = Path(directory)
            (corpus / "manifest.json").write_text("{}", encoding="utf-8")
            environment = build_fixture(corpus)
            environment.update({
                "FIRMAWARE_UPCOMING_URI": str(corpus / "upcoming_deployments.csv"),
                "FIRMAWARE_CORPUS_DIR": str(corpus),
                "FIRMAWARE_SEARCH_ENDPOINT": "https://example.invalid",
                "FIRMAWARE_FOUNDRY_ENDPOINT": "https://example.invalid",
                "FIRMAWARE_FOUNDRY_EMBEDDING_DEPLOYMENT": "test",
            })
            with (
                patch("importlib.util.find_spec", side_effect=lambda name, *args, **kwargs:
                      object() if name == "azure.identity" else find_spec(name, *args, **kwargs)),
                patch("firmaware.rag.corpus.load_manifest", return_value={"documents": []}),
                patch("firmaware.rag.azure_search.backend_from_env", return_value=object()),
                patch("firmaware.rag.generate.generator_from_env", return_value=None),
                patch("firmaware.rag.explain.explain", return_value=result),
            ):
                page = self.start(environment)
                self.picker(page, "Select a deployment").set_value("deployment-0001").run()
                next(button for button in page.button if "historical evidence" in button.label).click().run()
                self.assertEqual(page.exception, [])
                self.assertTrue(any("explanation withheld" in warning.value for warning in page.warning))
                self.assertTrue(any("Max CVSS: 9.6" in block.value for block in page.text))
                rendered = "\n".join(block.value for block in page.markdown)
                self.assertIn(exception, rendered)
                self.assertNotIn(result.rejected_text, rendered)

    def test_both_views_render_every_scored_deployment(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            page = self.start(build_fixture(Path(directory)))

            page.radio[0].set_value("Fleet Overview").run()
            self.assertEqual(page.exception, [])
            self.assertEqual(len(page.dataframe[0].value), 12)

            page.radio[0].set_value("Deployment Inspector").run()
            picker = self.picker(page, "Select a deployment")
            deployments = [
                option
                for option in picker.options
                if str(option).startswith("deployment-")
            ]
            self.assertEqual(len(deployments), 12)
            for deployment in deployments[:3]:
                self.picker(page, "Select a deployment").set_value(deployment).run()
                self.assertEqual(page.exception, [])

    def test_bare_checkout_renders_the_committed_demo_fixtures(self) -> None:
        """Streamlit Community Cloud serves a clone where the pipeline never ran.

        Nothing is configured and outputs/ artifacts/ data/ hold no results, so
        the page has to reach the demo fixtures on its own or it ships blank.
        """
        unconfigured = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith("FIRMAWARE_")
        }
        # Ordered so chdir unwinds first: Windows refuses to delete the
        # process's own working directory.
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict(os.environ, unconfigured, clear=True),
            chdir(directory),
        ):
            page = AppTest.from_file(str(APP), default_timeout=180).run()

            self.assertEqual(page.exception, [])
            self.assertFalse(page.error)

            page.radio[0].set_value("Fleet Overview").run()
            expected = len(pd.read_csv(ROOT / "demo" / "scores.csv"))
            self.assertEqual(len(page.dataframe[0].value), expected)

    def test_page_reports_missing_scores_instead_of_crashing(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            environment = build_fixture(Path(directory))
            Path(environment["FIRMAWARE_SCORES_URI"]).unlink()

            page = self.start(environment)

            self.assertEqual(page.exception, [])
            self.assertTrue(page.error)
            self.assertIn("No scores found", page.error[0].value)

    def test_decisions_and_bands_follow_the_champion_threshold(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            page = self.start(build_fixture(Path(directory), threshold=0.4))
            page.radio[0].set_value("Fleet Overview").run()

            rendered = " ".join(str(block.value) for block in page.markdown)
            self.assertIn("0.4000", rendered)

            register = page.dataframe[0].value
            probability = (
                register["P(Failure)"].astype(str).str.rstrip("%").astype(float) / 100
            )
            decision = register["Prediction"].astype(str)

            self.assertTrue(probability.between(0, 1).all())
            self.assertTrue(decision.eq("NO_GO").any() and decision.eq("GO").any())
            self.assertTrue(((probability >= 0.4) == decision.eq("NO_GO")).all())
            self.assertTrue(
                (register["Band"].astype(str).eq("HIGH") == (probability >= 0.4)).all()
            )

    def test_gauge_zones_track_the_champion_threshold(self) -> None:
        """A hardcoded cutoff would make the gauge contradict model.score_dataframe."""
        with tempfile.TemporaryDirectory() as directory:
            page = self.start(build_fixture(Path(directory), threshold=0.4))
            page.radio[0].set_value("Fleet Overview").run()

            gauge = json.loads(page.get("plotly_chart")[0].proto.spec)["data"][0][
                "gauge"
            ]

            self.assertEqual(gauge["steps"][0]["range"], [0, 20.0])
            self.assertEqual(gauge["steps"][1]["range"], [20.0, 40.0])
            self.assertEqual(gauge["steps"][2]["range"], [40.0, 100])
            self.assertEqual(gauge["threshold"]["value"], 40.0)

    def test_gauge_zones_follow_the_run_not_the_current_champion(self) -> None:
        """The threshold that explains a row's band is the one it was scored
        with. Selecting an earlier run is exactly when that differs from the
        champion, and redrawing the zones around a decision the run never made
        would put the needle in a colour that contradicts the band beside it."""
        with tempfile.TemporaryDirectory() as directory:
            page = self.start(
                build_fixture(
                    Path(directory),
                    threshold=0.4,
                    run_threshold=0.18,
                    run_version="7",
                )
            )
            page.radio[0].set_value("Fleet Overview").run()
            self.assertEqual(page.exception, [])

            gauge = json.loads(page.get("plotly_chart")[0].proto.spec)["data"][0][
                "gauge"
            ]
            self.assertEqual(gauge["threshold"]["value"], 18.0)
            self.assertEqual(gauge["steps"][1]["range"], [9.0, 18.0])

            rendered = " ".join(str(block.value) for block in page.markdown)
            self.assertIn("0.1800", rendered)
            self.assertNotIn("0.4000", rendered)

    def test_azure_needs_no_champion_pointer(self) -> None:
        """Azure leaves the artifacts container empty on purpose -- the model
        registry versions the run there -- so a page that insisted on a champion
        pointer would warn on every load about a design decision."""
        with tempfile.TemporaryDirectory() as directory:
            page = self.start(
                build_fixture(
                    Path(directory),
                    run_threshold=0.18,
                    run_version="7",
                    champion=False,
                )
            )
            page.radio[0].set_value("Fleet Overview").run()

            self.assertEqual(page.exception, [])
            warnings = " ".join(str(block.value) for block in page.warning)
            self.assertNotIn("Champion metadata unavailable", warnings)

            rendered = " ".join(str(block.value) for block in page.markdown)
            self.assertIn("0.1800", rendered)
            self.assertIn("version 7", rendered)

    def test_a_threshold_that_cannot_be_attributed_is_not_used(self) -> None:
        """More than one value across the rows means runs have been mixed, so it
        describes only some of what is on screen. The champion pointer is the
        honest source then, not the first row's value."""
        with tempfile.TemporaryDirectory() as directory:
            page = self.start(
                build_fixture(
                    Path(directory),
                    threshold=0.4,
                    run_threshold=[0.18 if index % 2 else 0.25 for index in range(12)],
                )
            )
            page.radio[0].set_value("Fleet Overview").run()

            self.assertEqual(page.exception, [])
            rendered = " ".join(str(block.value) for block in page.markdown)
            self.assertIn("0.4000", rendered)
            self.assertNotIn("0.1800", rendered)

    def test_an_assumed_threshold_says_that_it_is_assumed(self) -> None:
        """With neither source the gauge zones are a guess, and they are the only
        thing telling a reader where the bands sit -- so the guess is labelled
        rather than presented as measurement."""
        with tempfile.TemporaryDirectory() as directory:
            page = self.start(build_fixture(Path(directory), champion=False))
            page.radio[0].set_value("Fleet Overview").run()

            self.assertEqual(page.exception, [])
            rendered = " ".join(str(block.value) for block in page.markdown)
            self.assertIn("(assumed)", rendered)

    def test_operator_can_select_an_earlier_scoring_run(self) -> None:
        """A scores directory holds one immutable object per run, newest last."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            environment = build_fixture(root)
            runs = root / "scores"
            runs.mkdir()
            full = pd.read_csv(environment["FIRMAWARE_SCORES_URI"])
            full.to_csv(runs / "scores_20260730T000000000001Z_run-a.csv", index=False)
            full.head(3).to_csv(
                runs / "scores_20260731T000000000001Z_run-b.csv", index=False
            )
            environment["FIRMAWARE_SCORES_URI"] = str(runs)

            page = self.start(environment)
            page.radio[0].set_value("Fleet Overview").run()
            self.assertEqual(page.exception, [])
            self.assertEqual(len(page.dataframe[0].value), 3)  # newest run by default

            selector = self.picker(page, "Scoring run")
            self.assertEqual(len(selector.options), 2)
            selector.set_value(
                str(runs / "scores_20260730T000000000001Z_run-a.csv")
            ).run()
            self.assertEqual(page.exception, [])
            self.assertEqual(len(page.dataframe[0].value), 12)

    def write_runs_with_smoke(self, root: Path, real: bool) -> tuple[dict, Path]:
        """Every deploy publishes a smoke run through the real batch path, so in
        practice the newest objects are smoke runs, with real runs behind them."""
        environment = build_fixture(root)
        runs = root / "scores"
        runs.mkdir()
        full = pd.read_csv(environment["FIRMAWARE_SCORES_URI"])
        if real:
            full.to_csv(runs / "scores_20260730T000000000001Z_real.csv", index=False)
        smoke = full.head(5).assign(
            deployment_id=[f"smoke-00{n}" for n in range(1, 6)]
        )
        for stamp in ("20260731", "20260801"):
            smoke.to_csv(
                runs / f"scores_{stamp}T000000000001Z_smoke.csv", index=False
            )
        environment["FIRMAWARE_SCORES_URI"] = str(runs)
        return environment, runs

    def test_page_opens_on_the_newest_run_that_is_not_a_smoke_test(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            environment, runs = self.write_runs_with_smoke(Path(directory), real=True)

            page = self.start(environment)
            page.radio[0].set_value("Fleet Overview").run()
            self.assertEqual(page.exception, [])
            self.assertEqual(len(page.dataframe[0].value), 12)

            # Smoke runs stay selectable; they are skipped only as the default.
            selector = self.picker(page, "Scoring run")
            self.assertEqual(len(selector.options), 3)
            selector.set_value(
                str(runs / "scores_20260801T000000000001Z_smoke.csv")
            ).run()
            self.assertEqual(page.exception, [])
            self.assertEqual(len(page.dataframe[0].value), 5)

    def test_only_smoke_runs_still_open_on_the_newest(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            environment, runs = self.write_runs_with_smoke(Path(directory), real=False)

            page = self.start(environment)
            page.radio[0].set_value("Fleet Overview").run()
            self.assertEqual(page.exception, [])
            self.assertEqual(len(page.dataframe[0].value), 5)
            self.assertEqual(
                self.picker(page, "Scoring run").value,
                str(runs / "scores_20260801T000000000001Z_smoke.csv"),
            )

    def test_the_smoke_fixture_ids_are_what_the_page_skips(self) -> None:
        """The page recognises smoke runs by id prefix; renaming the fixture's
        rows would silently put smoke data back on the default view."""
        fixture = pd.read_csv(
            ROOT / "deploy" / "azure" / "fixtures" / "upcoming_smoke.csv"
        )
        prefix = re.search(
            r'^SMOKE_ID_PREFIX = "([^"]+)"$',
            APP.read_text(encoding="utf-8"),
            re.MULTILINE,
        ).group(1)
        self.assertTrue(fixture["deployment_id"].str.startswith(prefix).all())

    def test_risk_flag_panel_matches_the_underlying_deployment_data(self) -> None:
        """A panel with every switch off must mean no flags, not a failed render."""
        with tempfile.TemporaryDirectory() as directory:
            environment = build_fixture(Path(directory))
            page = self.start(environment)
            page.radio[0].set_value("Deployment Inspector").run()

            upcoming = pd.read_csv(
                Path(environment["FIRMAWARE_DATA_URI"]) / "upcoming_deployments.csv"
            )
            derived = derive_features(
                validate(upcoming, "scoring"), "scoring"
            ).reset_index()
            context = upcoming.merge(
                derived[["deployment_id", "major_version_changed"]],
                on="deployment_id",
                how="left",
            )

            seen_all_raised = False
            seen_all_clear = False
            for record in context.to_dict("records"):
                deployment = record["deployment_id"]
                expected = sorted(
                    label for label, rule in FLAG_RULES.items() if rule(record)
                )
                self.picker(page, "Select a deployment").set_value(deployment).run()
                self.assertEqual(page.exception, [])

                grid = next(
                    str(block.value)
                    for block in page.markdown
                    if 'class="fa-switch-grid"' in str(block.value)
                )
                switches = SWITCH_PATTERN.findall(grid)
                shown = sorted(
                    label for css, label in switches if "active" in css
                )

                self.assertEqual(len(switches), len(FLAG_RULES), deployment)
                self.assertEqual(shown, expected, deployment)

                headers = " ".join(
                    str(block.value)
                    for block in page.markdown
                    if "Risk Flag Panel" in str(block.value)
                )
                self.assertIn(
                    f"{len(expected)} of {len(FLAG_RULES)} raised", headers
                )

                seen_all_raised = seen_all_raised or len(expected) == len(FLAG_RULES)
                seen_all_clear = seen_all_clear or not expected

            self.assertTrue(seen_all_raised, "fixture never raises every flag")
            self.assertTrue(seen_all_clear, "fixture never leaves the panel clear")

    def test_page_never_writes_to_the_pipeline_locations(self) -> None:
        """The page is read-only, so rendering must not create or mutate files."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            page = self.start(build_fixture(root))
            before = {
                path: path.stat().st_mtime_ns
                for path in sorted(root.rglob("*"))
                if path.is_file()
            }

            page.radio[0].set_value("Fleet Overview").run()
            self.assertEqual(page.exception, [])

            after = {
                path: path.stat().st_mtime_ns
                for path in sorted(root.rglob("*"))
                if path.is_file()
            }
            self.assertEqual(before, after)

    def _seed_workflow_db(self, db_path: Path, deployment_id: str = "deployment-0001") -> tuple[str, int]:
        from firmaware.agents.contracts import (
            CheckerAssessment,
            MLAssessment,
            OrchestratorResult,
            PolicyAssessment,
            RAGAssessment,
            StepTrace,
        )
        from firmaware.agents.store import SQLiteStore

        store = SQLiteStore(db_path)
        ml = MLAssessment(
            deployment_id=deployment_id,
            site_id="SITE_001",
            vendor_name="Moxa",
            device_type="EdgeAI-Node",
            site_criticality="HIGH",
            prediction="GO",
            risk_band="MEDIUM",
            probability=0.3759,
            threshold=0.40,
            model_run="run-under-test",
            unseen_categories={"vendor_name": "Moxa"},
            active_flags=["high_criticality_site"],
            context_block=f"Deployment: {deployment_id}\nVendor: Moxa",
        )
        res = OrchestratorResult(
            run_id="run-ui-001",
            deployment_id=deployment_id,
            prompt_version="deadbeef1234",
            index_version="local",
            verdict="recommend_caution",
            verdict_reasons=["ML untrusted", "RAG untrusted"],
            ml=ml,
            policy=PolicyAssessment(deployment_id, "HIGH", [], False, False, []),
            rag=RAGAssessment(
                deployment_id=deployment_id,
                verdict="insufficient_evidence",
                reasons=["no Moxa evidence in the corpus"],
                matched_chunks=0,
                distinct_docs=0,
                mean_score=None,
                grounded_flags=[],
                queries_run=["q"],
                refinement_hops=0,
                evidence_hits=[],
                all_routes={"evidence": []},
            ),
            checker=CheckerAssessment(
                deployment_id=deployment_id,
                ml_trusted=False,
                ml_trust_reasons=["ML saw unseen vendor_name='Moxa'"],
                rag_trusted=False,
                rag_trust_reasons=["no Moxa evidence in the corpus"],
                agree=None,
                agreement_reason="Skipped because RAG is untrusted.",
                independent_corroboration=False,
            ),
            traces=[StepTrace("ml_specialist", "ok", 5)],
        )
        store.record_agent_run(res)
        store.write_deployment_status(deployment_id, "HUMAN_APPROVAL_NEEDED", 0.3759, res.run_id)
        rec = store.upsert_recipient("SITE_001", "security_lead", "sec@contoso.com")
        req_id, _ = store.create_approval_request(
            deployment_id=deployment_id,
            run_id=res.run_id,
            recipient_id=rec.recipient_id,
            status="waiting",
            briefing_subject=f"Review {deployment_id}",
            briefing_body=f"Deployment {deployment_id} needs review.",
            briefing_sent_at="2026-12-25T10:00:00Z",
        )
        store.record_outcome(deployment_id, "ROLLBACK", "seed@contoso.com", notes="Initial test")
        return f"sqlite:///{db_path.as_posix()}", req_id

    def test_readonly_mode_shows_persisted_status_with_zero_write_controls(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            environment = build_fixture(root)
            db_uri, _ = self._seed_workflow_db(root / "workflow.db")
            environment.update(
                {
                    "FIRMAWARE_WORKFLOW_MODE": "readonly",
                    "FIRMAWARE_WORKFLOW_DB_URI": db_uri,
                    "FIRMAWARE_CORPUS_DIR": str(root / "no-corpus"),
                }
            )
            page = self.start(environment)
            self.assertEqual(page.exception, [])
            self.assertNotIn("Approval Queue", page.radio[0].options)

            self.picker(page, "Select a deployment").set_value("deployment-0001").run()
            self.assertEqual(page.exception, [])
            rendered = "\n".join(str(b.value) for b in page.markdown)
            self.assertIn("Agentic Workflow Status (Read-Only)", rendered)
            self.assertIn("HUMAN_APPROVAL_NEEDED", rendered)
            self.assertIn("RECOMMEND CAUTION", rendered)
            self.assertIn("ROLLBACK", rendered)
            # Zero operator write buttons in readonly mode
            labels = [b.label for b in page.button]
            self.assertEqual(labels, [])

    def test_operator_mode_without_entra_headers_fails_closed_to_readonly(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            environment = build_fixture(root)
            db_uri, _ = self._seed_workflow_db(root / "workflow.db")
            environment.update(
                {
                    "FIRMAWARE_WORKFLOW_MODE": "operator",
                    "FIRMAWARE_WORKFLOW_DB_URI": db_uri,
                    "FIRMAWARE_CORPUS_DIR": str(root / "no-corpus"),
                }
            )
            with patch("streamlit.context") as mock_ctx:
                mock_ctx.headers = {}
                page = self.start(environment)
                self.assertEqual(page.exception, [])
                self.assertTrue(
                    any("Downgraded to read-only mode" in w.value for w in page.warning)
                )
                self.assertNotIn("Approval Queue", page.radio[0].options)
                self.picker(page, "Select a deployment").set_value("deployment-0001").run()
                self.assertEqual([b.label for b in page.button], [])

    def test_local_dev_actor_works_only_on_loopback_and_never_on_remote_host(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            environment = build_fixture(root)
            db_uri, _ = self._seed_workflow_db(root / "workflow.db")
            environment.update(
                {
                    "FIRMAWARE_WORKFLOW_MODE": "operator",
                    "FIRMAWARE_WORKFLOW_DB_URI": db_uri,
                    "FIRMAWARE_LOCAL_DEV_ACTOR": "dev@local",
                    "FIRMAWARE_CORPUS_DIR": str(root / "no-corpus"),
                }
            )
            # Remote host must ignore FIRMAWARE_LOCAL_DEV_ACTOR and fail closed
            with patch("streamlit.context") as mock_ctx:
                mock_ctx.headers = {"Host": "ca-firmaware-dev.azurecontainerapps.io"}
                page = self.start(environment)
                self.assertNotIn("Approval Queue", page.radio[0].options)
                self.assertTrue(
                    any("Downgraded to read-only mode" in w.value for w in page.warning)
                )

            # Loopback localhost unlocks operator mode for local developer testing
            with patch("streamlit.context") as mock_ctx:
                mock_ctx.headers = {"Host": "localhost:8501"}
                page = self.start(environment)
                self.assertEqual(page.exception, [])
                self.assertIn("Approval Queue", page.radio[0].options)

    def test_azuresql_uri_degrades_gracefully_without_pyodbc(self) -> None:
        """The lean public app image installs `app,azure` without `pyodbc`; setting
        FIRMAWARE_WORKFLOW_DB_URI=azuresql://... must never crash the page."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            environment = build_fixture(root)
            environment.update(
                {
                    "FIRMAWARE_WORKFLOW_MODE": "readonly",
                    "FIRMAWARE_WORKFLOW_DB_URI": (
                        "azuresql://sql-firmaware-dev-fa7k.database.windows.net/firmaware-workflow"
                    ),
                    "FIRMAWARE_CORPUS_DIR": str(root / "no-corpus"),
                }
            )
            with patch(
                "importlib.util.find_spec",
                side_effect=lambda name, *args, **kwargs: (
                    None if name == "pyodbc" else find_spec(name, *args, **kwargs)
                ),
            ):
                page = self.start(environment)
                self.assertEqual(page.exception, [])
                self.assertNotIn("Approval Queue", page.radio[0].options)
                self.assertEqual(list(page.warning), [])

                # Operator mode also stays up and surfaces a clear warning
                environment["FIRMAWARE_WORKFLOW_MODE"] = "operator"
                with patch("streamlit.context") as mock_ctx:
                    mock_ctx.headers = {"X-MS-CLIENT-PRINCIPAL-NAME": "operator@contoso.com"}
                    op_page = self.start(environment)
                    self.assertEqual(op_page.exception, [])
                    self.assertTrue(
                        any("pyodbc" in w.value for w in op_page.warning),
                        "operator mode should warn when pyodbc is missing",
                    )

    def test_authenticated_operator_briefing_button_appears_only_on_caution(self) -> None:
        from firmaware.agents.contracts import (
            CheckerAssessment,
            MLAssessment,
            OrchestratorResult,
            PolicyAssessment,
            RAGAssessment,
            StepTrace,
        )

        def _make_orch(verdict: str) -> OrchestratorResult:
            ml = MLAssessment(
                deployment_id="deployment-0001",
                site_id="SITE_001",
                vendor_name="Siemens",
                device_type="PLC",
                site_criticality="LOW",
                prediction="GO",
                risk_band="LOW",
                probability=0.05,
                threshold=0.40,
                model_run="run-under-test",
                unseen_categories={},
                active_flags=[],
                context_block="Deployment: deployment-0001\nVendor: Siemens",
            )
            return OrchestratorResult(
                run_id=f"run-{verdict}",
                deployment_id="deployment-0001",
                prompt_version="deadbeef1234",
                index_version="local",
                verdict=verdict,  # type: ignore[arg-type]
                verdict_reasons=[f"reason for {verdict}"],
                ml=ml,
                policy=PolicyAssessment("deployment-0001", "LOW", [], False, False, []),
                rag=RAGAssessment(
                    deployment_id="deployment-0001",
                    verdict="no_flag_evidence",
                    reasons=[],
                    matched_chunks=0,
                    distinct_docs=0,
                    mean_score=None,
                    grounded_flags=[],
                    queries_run=["q"],
                    refinement_hops=0,
                    evidence_hits=[],
                    all_routes={"evidence": []},
                ),
                checker=CheckerAssessment(
                    deployment_id="deployment-0001",
                    ml_trusted=verdict == "recommend_deploy",
                    ml_trust_reasons=[],
                    rag_trusted=verdict == "recommend_deploy",
                    rag_trust_reasons=[],
                    agree=None,
                    agreement_reason="Checked.",
                    independent_corroboration=False,
                ),
                traces=[StepTrace("ml_specialist", "ok", 2)],
            )

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "manifest.json").write_text("{}", encoding="utf-8")
            environment = build_fixture(root)
            db_uri = f"sqlite:///{(root / 'op.db').as_posix()}"
            environment.update(
                {
                    "FIRMAWARE_WORKFLOW_MODE": "operator",
                    "FIRMAWARE_WORKFLOW_DB_URI": db_uri,
                    "FIRMAWARE_UPCOMING_URI": str(root / "upcoming_deployments.csv"),
                    "FIRMAWARE_CORPUS_DIR": str(root),
                    "FIRMAWARE_SEARCH_ENDPOINT": "https://example.invalid",
                    "FIRMAWARE_FOUNDRY_ENDPOINT": "https://example.invalid",
                    "FIRMAWARE_FOUNDRY_EMBEDDING_DEPLOYMENT": "test",
                }
            )
            for verdict, expect_brief_button in (
                ("recommend_deploy", False),
                ("recommend_caution", True),
            ):
                with (
                    self.subTest(verdict=verdict),
                    patch("streamlit.context") as mock_ctx,
                    patch(
                        "importlib.util.find_spec",
                        side_effect=lambda name, *args, **kwargs: (
                            object() if name == "azure.identity" else find_spec(name, *args, **kwargs)
                        ),
                    ),
                    patch("firmaware.rag.corpus.load_manifest", return_value={"documents": []}),
                    patch("firmaware.rag.azure_search.backend_from_env", return_value=object()),
                    patch("firmaware.rag.generate.generator_from_env", return_value=None),
                    patch(
                        "firmaware.agents.orchestrator.run_orchestrator",
                        return_value=_make_orch(verdict),
                    ),
                ):
                    mock_ctx.headers = {"X-MS-CLIENT-PRINCIPAL-NAME": "operator@contoso.com"}
                    page = self.start(environment)
                    self.picker(page, "Select a deployment").set_value("deployment-0001").run()
                    next(
                        b for b in page.button if b.label == "Run Cross-Checker Assessment"
                    ).click().run()
                    self.assertEqual(page.exception, [])
                    has_brief = any(
                        b.label == "Run Decision Briefing Agent" for b in page.button
                    )
                    self.assertEqual(has_brief, expect_brief_button)

    def test_authenticated_operator_approval_queue_and_outcome_write_back(self) -> None:
        from firmaware.agents.store import SQLiteStore

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            environment = build_fixture(root)
            db_path = root / "workflow.db"
            db_uri, req_id = self._seed_workflow_db(db_path)
            environment.update(
                {
                    "FIRMAWARE_WORKFLOW_MODE": "operator",
                    "FIRMAWARE_WORKFLOW_DB_URI": db_uri,
                    "FIRMAWARE_CORPUS_DIR": str(root / "no-corpus"),
                }
            )
            with patch("streamlit.context") as mock_ctx:
                mock_ctx.headers = {"X-MS-CLIENT-PRINCIPAL-NAME": "alice@contoso.com"}
                page = self.start(environment)
                self.assertIn("Approval Queue", page.radio[0].options)
                page.radio[0].set_value("Approval Queue").run()
                self.assertEqual(page.exception, [])

                # Approve open request #1 as alice@contoso.com
                next(b for b in page.button if b.label == f"Approve #{req_id}").click().run()
                self.assertEqual(page.exception, [])

                store = SQLiteStore(db_path)
                reqs = store.list_approval_requests(deployment_id="deployment-0001")
                self.assertEqual(reqs[0]["status"], "approved")
                self.assertEqual(store.get_latest_status("deployment-0001")["status"], "APPROVED")

                # Record a post-deployment outcome via the form (set form inputs
                # before submitting once; an intermediate .run() drops unsubmitted
                # st.form widget edits in Streamlit 1.66+).
                next(
                    s for s in page.selectbox if s.label == "Deployment ID"
                ).set_value("deployment-0001")
                next(
                    s for s in page.selectbox if s.label == "Actual outcome"
                ).set_value("FAILED")
                next(
                    b for b in page.button if b.label == "Record Outcome"
                ).click().run()
                self.assertEqual(page.exception, [])

                outcomes = store.get_outcomes("deployment-0001")
                self.assertTrue(
                    any(
                        o["actual_outcome"] == "FAILED"
                        and o["recorded_by"] == "alice@contoso.com"
                        for o in outcomes
                    )
                )


if __name__ == "__main__":
    unittest.main()
