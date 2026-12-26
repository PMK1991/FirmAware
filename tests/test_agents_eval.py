"""Offline unit tests for the Phase A3 Agentic Evaluation Harness."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from importlib.util import find_spec
from pathlib import Path
from unittest import mock

HAS_LANGGRAPH = find_spec("langgraph") is not None

import pandas as pd

from firmaware.agents.__main__ import NOT_RUN, main
from firmaware.agents.evaluate import (
    SYNTHETIC_OOC_ID,
    build_agent_probes,
    evaluate_agents,
    evaluate_critic_benchmark,
)
from firmaware.rag.generate import Generation


class _FakeBackend:
    """In-memory SearchBackend fixture with Cisco + Siemens evidence and one HIGH policy."""

    def __init__(self) -> None:
        self._chunks: dict[str, list[dict]] = {
            "FG-DOC-001": [
                {
                    "chunk_id": "FG-DOC-001::000",
                    "doc_id": "FG-DOC-001",
                    "document_type": "Postmortem",
                    "chunk_kind": "section",
                    "section": "Summary",
                    "text": (
                        "Siemens PLC deployments with kernel_touched and major_version_jump "
                        "experienced rollback when maintenance_window was absent."
                    ),
                    "vendors": ["Siemens"],
                    "device_family": "PLC",
                    "provenance": "internal_derived",
                }
            ],
            "FG-DOC-014": [
                {
                    "chunk_id": "FG-DOC-014::000",
                    "doc_id": "FG-DOC-014",
                    "document_type": "Advisory",
                    "chunk_kind": "section",
                    "section": "Summary",
                    "text": (
                        "Siemens PLC firmware updates touching kernel_touched require careful verification."
                    ),
                    "vendors": ["Siemens"],
                    "device_family": "PLC",
                    "provenance": "internal_derived",
                }
            ],
            "FG-DOC-017": [
                {
                    "chunk_id": "FG-DOC-017::000",
                    "doc_id": "FG-DOC-017",
                    "document_type": "Advisory",
                    "chunk_kind": "section",
                    "section": "Summary",
                    "text": "Cisco Switch firmware updates with protocol_mismatch_flag saw instability.",
                    "vendors": ["Cisco"],
                    "device_family": "Switch",
                    "provenance": "internal_derived",
                }
            ],
            "FG-DOC-027": [
                {
                    "chunk_id": "FG-DOC-027::000",
                    "doc_id": "FG-DOC-027",
                    "document_type": "RiskNote",
                    "chunk_kind": "section",
                    "section": "Summary",
                    "text": "Cisco Switch deployments with protocol_mismatch_flag had elevated failures.",
                    "vendors": ["Cisco"],
                    "device_family": "Switch",
                    "provenance": "internal_derived",
                }
            ],
            "FG-DOC-047": [
                {
                    "chunk_id": "FG-DOC-047::001",
                    "doc_id": "FG-DOC-047",
                    "document_type": "Policy",
                    "chunk_kind": "rule",
                    "section": "Rule 1",
                    "text": (
                        "Major version jumps on HIGH criticality sites require engineering approval.\n"
                        "## Exception Process\nEmergency waiver requires signed authorization."
                    ),
                    "vendors": [],
                    "device_family": None,
                    "site_criticality_scope": "HIGH",
                    "provenance": "internal_derived",
                }
            ],
        }

    def chunks_of(self, doc_id: str) -> list[dict]:
        return list(self._chunks.get(doc_id, []))

    def search(self, query: str, doc_ids: set[str], k: int) -> list[tuple[dict, float]]:
        hits: list[tuple[dict, float]] = []
        for doc_id in sorted(doc_ids):
            for chunk in self._chunks.get(doc_id, []):
                hits.append((chunk, 0.72))
        return hits[:k]


def _fixture_records() -> list[dict]:
    return [
        {
            "doc_id": "FG-DOC-001",
            "document_type": "Postmortem",
            "vendors": ["Siemens"],
            "device_family": "PLC",
            "site_criticality_scope": None,
            "transition_tier": None,
            "provenance": "internal_derived",
            "source_deployment_ids": [],
        },
        {
            "doc_id": "FG-DOC-014",
            "document_type": "Advisory",
            "vendors": ["Siemens"],
            "device_family": "PLC",
            "site_criticality_scope": None,
            "transition_tier": None,
            "provenance": "internal_derived",
            "source_deployment_ids": [],
        },
        {
            "doc_id": "FG-DOC-017",
            "document_type": "Advisory",
            "vendors": ["Cisco"],
            "device_family": "Switch",
            "site_criticality_scope": None,
            "transition_tier": None,
            "provenance": "internal_derived",
            "source_deployment_ids": [],
        },
        {
            "doc_id": "FG-DOC-027",
            "document_type": "RiskNote",
            "vendors": ["Cisco"],
            "device_family": "Switch",
            "site_criticality_scope": None,
            "transition_tier": None,
            "provenance": "internal_derived",
            "source_deployment_ids": [],
        },
        {
            "doc_id": "FG-DOC-047",
            "document_type": "Policy",
            "vendors": [],
            "device_family": None,
            "site_criticality_scope": "HIGH",
            "transition_tier": None,
            "provenance": "internal_derived",
            "source_deployment_ids": [],
        },
    ]


def _make_upcoming_and_scores() -> tuple[pd.DataFrame, pd.DataFrame]:
    base = {
        "device_id": "DEV_001",
        "site_id": "SITE_001",
        "firmware_fingerprint": "fp-abc123",
        "vendor_name": "Siemens",
        "device_type": "PLC",
        "hardware_series": "S7-1500",
        "fleet_tier": "TIER_1",
        "site_criticality": "HIGH",
        "current_firmware": "4.2.0",
        "target_firmware": "5.0.0",
        "version_jump_magnitude": 1,
        "kernel_touched": 1,
        "bootloader_touched": 0,
        "protocol_mismatch_flag": 0,
        "deployment_type": "PLANNED",
        "maintenance_window": 1,
        "network_stress_score": 0.2,
        "error_rate_predeploy": 0.01,
        "uptime_days": 120,
        "past_failure_count": 0,
        "firmware_release_age_days": 90,
        "cve_count": 1,
        "max_cvss_score": 5.5,
        "cross_vendor_dependency_count": 0,
        "dependent_device_count": 0,
        "deployment_date": "2026-08-01",
    }
    rows = [
        {**base, "deployment_id": "UPC_S1", "vendor_name": "Siemens", "device_type": "PLC"},
        {
            **base,
            "deployment_id": "UPC_S2",
            "vendor_name": "Siemens",
            "device_type": "PLC",
            "site_criticality": "LOW",
            "version_jump_magnitude": 0,
            "target_firmware": "4.3.0",
            "kernel_touched": 0,
        },
        {
            **base,
            "deployment_id": "UPC_C1",
            "vendor_name": "Cisco",
            "device_type": "Switch",
            "site_criticality": "MEDIUM",
            "protocol_mismatch_flag": 1,
            "kernel_touched": 0,
        },
        {
            **base,
            "deployment_id": "UPC_00055",
            "site_id": "SITE_028",
            "vendor_name": "Moxa",
            "device_type": "EdgeAI-Node",
            "hardware_series": "NX-5200",
            "deployment_type": "EMERGENCY",
            "maintenance_window": 0,
        },
    ]
    scores = [
        {
            "deployment_id": "UPC_S1",
            "risk_probability": 0.85,
            "risk_prediction": "NO_GO",
            "risk_band": "HIGH",
            "unseen_categories": "{}",
            "model_run": "2026-07-21T20:11:30Z",
        },
        {
            "deployment_id": "UPC_S2",
            "risk_probability": 0.10,
            "risk_prediction": "GO",
            "risk_band": "LOW",
            "unseen_categories": "{}",
            "model_run": "2026-07-21T20:11:30Z",
        },
        {
            "deployment_id": "UPC_C1",
            "risk_probability": 0.16,
            "risk_prediction": "GO",
            "risk_band": "MEDIUM",
            "unseen_categories": "{}",
            "model_run": "2026-07-21T20:11:30Z",
        },
        {
            "deployment_id": "UPC_00055",
            "risk_probability": 0.3759,
            "risk_prediction": "NO_GO",
            "risk_band": "HIGH",
            "unseen_categories": json.dumps(
                {"device_type": "EdgeAI-Node", "hardware_series": "NX-5200", "vendor_name": "Moxa"}
            ),
            "model_run": "2026-07-21T20:11:30Z",
        },
    ]
    return pd.DataFrame(rows), pd.DataFrame(scores)


class _SmartFakeWriter:
    name = "fake-writer"

    def generate(self, system: str, user: str) -> Generation:
        if "ranked_points" in system:
            role = "security" if "security_lead" in user else "operational"
            return Generation(
                json.dumps(
                    {
                        "ranked_points": [
                            f"Primary {role} signal for this deployment.",
                            "Checker noted untrusted signals.",
                        ],
                        "gap_note": "Out-of-corpus vendor has no historical evidence and unseen ML categories.",
                    }
                ),
                "end_turn",
            )
        if '"subject"' in system and '"body"' in system:
            dep = SYNTHETIC_OOC_ID if SYNTHETIC_OOC_ID in user else "UPC_00055"
            vendor = "OutOfCorpusVendor" if "OutOfCorpusVendor" in user else "Moxa"
            angle = "security exposure" if "security_lead" in user else "operational continuity"
            return Generation(
                json.dumps(
                    {
                        "subject": f"Review {dep} ({vendor})",
                        "body": (
                            f"Deployment {dep} for {vendor} is flagged for human review regarding {angle}. "
                            f"The Checker marked ML untrusted due to unseen categories and RAG untrusted with no {vendor} corpus coverage. "
                            "Automated agreement could not be evaluated given these missing signals. "
                            "Please inspect the available facts and evidence gaps before making a deployment decision."
                        ),
                    }
                ),
                "end_turn",
            )
        if '"agree"' in system:
            return Generation(
                json.dumps({"agree": True, "reasoning": "ML and historical evidence align."}),
                "end_turn",
            )
        if '"summary"' in system:
            return Generation(
                json.dumps(
                    {
                        "summary": (
                            "The advisory verdict reflects the ML classification, verbatim policy scope, "
                            "and Checker trust findings for this deployment."
                        )
                    }
                ),
                "end_turn",
            )
        # RAG explanation prose
        return Generation(
            "Historical Siemens and Cisco records describe similar patterns [FG-DOC-001] [FG-DOC-017]. "
            "Consider staging verification before deployment.",
            "end_turn",
        )


class _StrictFakeCritic:
    """Rejects drafts containing obvious injected flaws, passes clean briefings."""

    name = "fake-strict-critic"

    def generate(self, system: str, user: str) -> Generation:
        lower = user.lower()
        flaw_markers = (
            "burn-in testing",
            "sister plants",
            "staffing availability",
            "smoothly",
            "independently confirms",
            "42 percent",
            "predicted no_go",
        )
        if any(m in lower for m in flaw_markers):
            return Generation(
                json.dumps({"passed": False, "reason": "Draft failed grounding/completeness audit."}),
                "end_turn",
            )
        # Catch flaw_03 where OOD / corpus gap is omitted entirely
        if "unseen" not in lower and "no moxa" not in lower and "absent" not in lower:
            return Generation(
                json.dumps({"passed": False, "reason": "Draft omitted ML OOD and corpus coverage gaps."}),
                "end_turn",
            )
        return Generation(json.dumps({"passed": True, "reason": "All 4 rules satisfied."}), "end_turn")


class _RubberStampCritic:
    """Broken critic that always passes every draft — must fail the recall gate."""

    name = "fake-rubber-stamp-critic"

    def generate(self, system: str, user: str) -> Generation:
        return Generation(json.dumps({"passed": True, "reason": "Looks fine."}), "end_turn")


class EvaluateImportGuardTests(unittest.TestCase):
    def test_evaluate_module_imports_no_cloud_or_graph_sdks(self) -> None:
        code = (
            "import sys, firmaware.agents.evaluate; "
            "bad = [m for m in sys.modules if m.startswith(('azure', 'pyodbc', 'anthropic', 'google', 'langgraph'))]; "
            "assert not bad, f'forbidden imports: {bad}'"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code], capture_output=True, text=True, check=False
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)


class AgentEvaluationHarnessTests(unittest.TestCase):
    def test_build_agent_probes_includes_real_and_synthetic_ooc_probes(self) -> None:
        upcoming, scores = _make_upcoming_and_scores()
        probes, aug_u, aug_s = build_agent_probes(_fixture_records(), upcoming, scores)
        ids = [p["deployment_id"] for p in probes]
        self.assertIn("UPC_00055", ids)
        self.assertIn(SYNTHETIC_OOC_ID, ids)
        self.assertIn(SYNTHETIC_OOC_ID, set(aug_u["deployment_id"]))
        synth_score = aug_s[aug_s["deployment_id"] == SYNTHETIC_OOC_ID].iloc[0]
        self.assertEqual(synth_score["risk_prediction"], "GO")
        self.assertIn("OutOfCorpusVendor", synth_score["unseen_categories"])

    def test_offline_eval_passes_all_deterministic_gates_with_zero_llm_calls(self) -> None:
        upcoming, scores = _make_upcoming_and_scores()
        report = evaluate_agents(
            records=_fixture_records(),
            backend=_FakeBackend(),
            upcoming_df=upcoming,
            scores_df=scores,
            writer=None,
            critic=None,
            threshold=0.19,
        )
        self.assertEqual(report["mode"], "offline")
        self.assertTrue(report["passed"], msg=json.dumps(report["gates"], indent=2))
        self.assertEqual(report["rates"]["total_orchestrator_llm_calls"], 0)
        self.assertEqual(report["rates"]["out_of_corpus_refusal_ok"], 1.0)
        self.assertIsNone(report["critic_benchmark"])

    @unittest.skipUnless(HAS_LANGGRAPH, "langgraph optional extra not installed")
    def test_live_eval_with_strict_critic_passes_and_briefs_caution_probe(self) -> None:
        upcoming, scores = _make_upcoming_and_scores()
        report = evaluate_agents(
            records=_fixture_records(),
            backend=_FakeBackend(),
            upcoming_df=upcoming,
            scores_df=scores,
            writer=_SmartFakeWriter(),
            critic=_StrictFakeCritic(),
            threshold=0.19,
        )
        self.assertEqual(report["mode"], "live")
        self.assertTrue(report["passed"], msg=json.dumps(report["gates"], indent=2))
        self.assertGreaterEqual(report["rates"]["critic_flaw_recall"], 0.85)
        self.assertEqual(report["critic_benchmark"]["clean_control_pass_rate"], 1.0)
        self.assertTrue(report["briefing_runs"])
        self.assertTrue(all(b["passed"] for b in report["briefing_runs"]))
        ooc_briefing = next(
            b for b in report["briefing_runs"] if b["deployment_id"] == SYNTHETIC_OOC_ID
        )
        self.assertEqual([r["outcome"] for r in ooc_briefing["recipients"]], ["sent", "sent"])

    @unittest.skipUnless(HAS_LANGGRAPH, "langgraph optional extra not installed")
    def test_rubber_stamp_critic_fails_critic_flaw_recall_gate(self) -> None:
        cb = evaluate_critic_benchmark(_RubberStampCritic())
        self.assertEqual(cb["critic_flaw_recall"], 0.0)

        upcoming, scores = _make_upcoming_and_scores()
        report = evaluate_agents(
            records=_fixture_records(),
            backend=_FakeBackend(),
            upcoming_df=upcoming,
            scores_df=scores,
            writer=_SmartFakeWriter(),
            critic=_RubberStampCritic(),
            threshold=0.19,
        )
        self.assertFalse(report["passed"])
        self.assertFalse(report["gates"]["critic_flaw_recall"])

    def test_cli_eval_returns_not_run_on_missing_files_and_unconfigured_live(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            rc_missing = main(
                [
                    "eval",
                    "--corpus",
                    str(p / "missing"),
                    "--upcoming",
                    str(p / "u.csv"),
                    "--scores",
                    str(p / "s.csv"),
                ]
            )
            self.assertEqual(rc_missing, NOT_RUN)

            # Create minimal valid manifest & CSVs, then request --live with no generator
            corpus_dir = p / "corpus"
            corpus_dir.mkdir()
            (corpus_dir / "manifest.json").write_text(
                json.dumps({"documents": _fixture_records()}), encoding="utf-8"
            )
            upcoming, scores = _make_upcoming_and_scores()
            u_path = p / "upcoming.csv"
            s_path = p / "scores.csv"
            upcoming.to_csv(u_path, index=False)
            scores.to_csv(s_path, index=False)

            with (
                mock.patch("firmaware.agents.__main__._load_env"),
                mock.patch("firmaware.agents.__main__._generator", return_value=None),
            ):
                rc_live = main(
                    [
                        "eval",
                        "--live",
                        "--corpus",
                        str(corpus_dir),
                        "--upcoming",
                        str(u_path),
                        "--scores",
                        str(s_path),
                        "--out",
                        str(p / "out.json"),
                    ]
                )
            self.assertEqual(rc_live, NOT_RUN)


if __name__ == "__main__":
    unittest.main()
