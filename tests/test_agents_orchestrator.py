"""Offline tests for Phase A1: Assessment Orchestrator, Specialists, Checker, and Structured Envelope."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import pandas as pd

from firmaware.agents.checker import run_checker
from firmaware.agents.contracts import (
    CheckerAssessment,
    MLAssessment,
    OrchestratorError,
    PolicyAssessment,
    PolicyRuleMatch,
    RAGAssessment,
)
from firmaware.agents.orchestrator import (
    decide_verdict,
    guard_checker_ready,
    guard_ml_ready,
    run_orchestrator,
)
from firmaware.agents.prompts import PROMPT_VERSION
from firmaware.agents.specialists.ml import run_ml_specialist
from firmaware.agents.specialists.policy import (
    classify_policy_rule,
    run_policy_specialist,
)
from firmaware.agents.specialists.rag import run_rag_specialist
from firmaware.agents.structured import generate_structured
from firmaware.rag.gate import GateConfig
from firmaware.rag.generate import Generation
from firmaware.rag.retrieval import Hit
from firmaware.schema import ContractViolation


class FakeGenerator:
    """Deterministic scripted generator for offline agent testing."""

    def __init__(self, replies: list[Generation | str], name: str = "fake-llm") -> None:
        self.name = name
        self._replies = list(replies)
        self.calls: list[tuple[str, str]] = []

    def generate(self, system: str, user: str) -> Generation:
        self.calls.append((system, user))
        if not self._replies:
            raise AssertionError("FakeGenerator ran out of scripted replies")
        item = self._replies.pop(0)
        return item if isinstance(item, Generation) else Generation(item, "end_turn")


class FakeBackend:
    """In-memory SearchBackend with deterministic query-keyed responses."""

    def __init__(
        self,
        chunks: list[dict],
        search_hook=None,
    ) -> None:
        self._chunks = chunks
        self._by_doc: dict[str, list[dict]] = {}
        for chunk in chunks:
            self._by_doc.setdefault(chunk["doc_id"], []).append(chunk)
        self._search_hook = search_hook
        self.search_calls: list[tuple[str, frozenset[str], int]] = []

    def search(self, query: str, doc_ids: frozenset[str], k: int) -> list[tuple[dict, float]]:
        self.search_calls.append((query, doc_ids, k))
        if self._search_hook is not None:
            return self._search_hook(query, doc_ids, k)
        matched = [
            chunk
            for doc_id in sorted(doc_ids)
            for chunk in self._by_doc.get(doc_id, [])
        ]
        return [(chunk, 0.90) for chunk in matched[:k]]

    def chunks_of(self, doc_id: str) -> list[dict]:
        return list(self._by_doc.get(doc_id, []))


def _upcoming_row(**overrides) -> dict:
    row = {
        "deployment_id": "UPC_00051",
        "device_id": "DEV_001",
        "site_id": "SITE_028",
        "firmware_fingerprint": "fp-abc",
        "vendor_name": "Siemens",
        "device_type": "PLC",
        "hardware_series": "S7-1500",
        "fleet_tier": "TIER_2",
        "site_criticality": "MEDIUM",
        "deployment_type": "SCHEDULED",
        "current_firmware": "4.1.0",
        "target_firmware": "5.0.0",
        "version_jump_magnitude": 6.0,
        "kernel_touched": 1,
        "bootloader_touched": 0,
        "protocol_mismatch_flag": 0,
        "maintenance_window": 1,
        "network_stress_score": 0.4,
        "error_rate_predeploy": 0.02,
        "uptime_days": 120.0,
        "past_failure_count": 1,
        "firmware_release_age_days": 45.0,
        "cve_count": 2,
        "max_cvss_score": 5.5,
        "cross_vendor_dependency_count": 0,
        "dependent_device_count": 3,
        "deployment_date": "2026-08-01",
    }
    row.update(overrides)
    return row


def _score_row(**overrides) -> dict:
    row = {
        "deployment_id": "UPC_00051",
        "risk_probability": 0.14,
        "risk_prediction": "GO",
        "risk_band": "MEDIUM",
        "unseen_categories": "{}",
        "model_run": "2026-07-21T20:11:30Z",
    }
    row.update(overrides)
    return row


def _siemens_corpus() -> tuple[list[dict], list[dict]]:
    records = [
        {
            "doc_id": "FG-DOC-001",
            "document_type": "Postmortem",
            "vendors": ["Siemens"],
            "device_family": "PLC",
            "transition_class": None,
            "site_criticality_scope": None,
            "provenance": "internal_derived",
        },
        {
            "doc_id": "FG-DOC-014",
            "document_type": "Advisory",
            "vendors": ["Siemens"],
            "device_family": "PLC",
            "transition_class": None,
            "site_criticality_scope": None,
            "provenance": "internal_derived",
        },
        {
            "doc_id": "FG-DOC-047",
            "document_type": "Policy",
            "vendors": [],
            "device_family": None,
            "transition_class": None,
            "site_criticality_scope": "MEDIUM",
            "provenance": "internal_derived",
        },
        {
            "doc_id": "FG-DOC-046",
            "document_type": "Policy",
            "vendors": [],
            "device_family": None,
            "transition_class": None,
            "site_criticality_scope": "HIGH",
            "provenance": "internal_derived",
        },
    ]
    chunks = [
        {
            "chunk_id": "FG-DOC-001_chunk_0",
            "doc_id": "FG-DOC-001",
            "document_type": "Postmortem",
            "chunk_kind": "prose",
            "vendors": ["Siemens"],
            "provenance": "internal_derived",
            "text": "Siemens PLC major_version_jump with kernel_touched caused rollback.",
        },
        {
            "chunk_id": "FG-DOC-001_chunk_1",
            "doc_id": "FG-DOC-001",
            "document_type": "Postmortem",
            "chunk_kind": "prose",
            "vendors": ["Siemens"],
            "provenance": "internal_derived",
            "text": "Siemens PLC kernel upgrade instability during major version change.",
        },
        {
            "chunk_id": "FG-DOC-014_chunk_0",
            "doc_id": "FG-DOC-014",
            "document_type": "Advisory",
            "chunk_kind": "prose",
            "vendors": ["Siemens"],
            "provenance": "internal_derived",
            "text": "Siemens advisory notes elevated failure risk on kernel_touched transitions.",
        },
        {
            "chunk_id": "FG-DOC-047_chunk_0",
            "doc_id": "FG-DOC-047",
            "document_type": "Policy",
            "chunk_kind": "rule",
            "vendors": [],
            "provenance": "internal_derived",
            "text": (
                "Rule 2: Firmware updates that trigger a kernel_touched flag are "
                "prohibited unless verified by the systems engineering team.\n"
                "## Exception Process\nSubmit a deviation request for approval."
            ),
        },
        {
            "chunk_id": "FG-DOC-046_chunk_0",
            "doc_id": "FG-DOC-046",
            "document_type": "Policy",
            "chunk_kind": "rule",
            "vendors": [],
            "provenance": "internal_derived",
            "text": (
                "Rule 4: Any device exhibiting a protocol_mismatch_flag is prohibited "
                "from automated updates.\n"
                "## Exception Process\nRequires signed authorization from CISO."
            ),
        },
    ]
    return records, chunks


class CloudAgnosticImportTests(unittest.TestCase):
    def test_agents_package_imports_no_cloud_or_graph_sdks(self) -> None:
        code = (
            "import sys, firmaware.agents; "
            "forbidden = [m for m in ('azure', 'google', 'anthropic', 'pyodbc', "
            "'sentence_transformers', 'langgraph') if m in sys.modules]; "
            "assert not forbidden, f'unexpected top-level imports: {forbidden}'"
        )
        completed = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr or completed.stdout)


class StructuredEnvelopeTests(unittest.TestCase):
    def test_retries_once_on_invalid_json_then_succeeds(self) -> None:
        gen = FakeGenerator(
            [
                "not json at all",
                '{"agree": true, "reasoning": "Both signals point the same way."}',
            ]
        )
        result = generate_structured(
            gen,
            "sys",
            "user",
            required_fields={"agree": bool, "reasoning": str},
            max_retries=1,
        )
        self.assertIsNone(result.error)
        self.assertEqual(result.attempts, 2)
        self.assertEqual(result.data, {"agree": True, "reasoning": "Both signals point the same way."})

    def test_fails_closed_after_retry_exhaustion(self) -> None:
        gen = FakeGenerator(["still broken", '{"agree": "yes", "reasoning": "bad type"}'])
        result = generate_structured(
            gen,
            "sys",
            "user",
            required_fields={"agree": bool, "reasoning": str},
            max_retries=1,
        )
        self.assertIsNone(result.data)
        self.assertEqual(result.attempts, 2)
        self.assertIn("failed after 2 attempt(s)", result.error or "")

    def test_rejects_bool_for_int_field(self) -> None:
        gen = FakeGenerator(['{"count": true}', '{"count": 3}'])
        result = generate_structured(gen, "sys", "user", required_fields={"count": int})
        self.assertEqual(result.attempts, 2)
        self.assertEqual(result.data, {"count": 3})

    def test_api_failure_returns_immediately_without_retry(self) -> None:
        gen = FakeGenerator([Generation(None, "API error 503")])
        result = generate_structured(gen, "sys", "user", required_fields={"agree": bool})
        self.assertIsNone(result.data)
        self.assertEqual(result.attempts, 1)
        self.assertIn("503", result.error or "")


class SpecialistTests(unittest.TestCase):
    def test_ml_specialist_reads_latest_score_and_parses_unseen(self) -> None:
        upcoming = pd.DataFrame([_upcoming_row(deployment_id="UPC_00055", vendor_name="Moxa")])
        scores = pd.DataFrame(
            [
                _score_row(deployment_id="UPC_00055", risk_prediction="GO", risk_probability=0.10),
                _score_row(
                    deployment_id="UPC_00055",
                    risk_prediction="NO_GO",
                    risk_band="HIGH",
                    risk_probability=0.3759,
                    unseen_categories='{"vendor_name":"Moxa","device_type":"EdgeAI-Node"}',
                ),
            ]
        )
        ml, _ = run_ml_specialist("UPC_00055", upcoming, scores, threshold=0.19)
        self.assertEqual(ml.prediction, "NO_GO")
        self.assertEqual(ml.probability, 0.3759)
        self.assertEqual(ml.threshold, 0.19)
        self.assertEqual(ml.unseen_categories, {"vendor_name": "Moxa", "device_type": "EdgeAI-Node"})
        self.assertIn("Vendor: Moxa", ml.context_block)

    def test_ml_specialist_rejects_missing_deployment(self) -> None:
        upcoming = pd.DataFrame([_upcoming_row()])
        scores = pd.DataFrame([_score_row()])
        with self.assertRaises(ContractViolation):
            run_ml_specialist("UPC_99999", upcoming, scores)

    def test_policy_classifier_ignores_exception_process_wording(self) -> None:
        advisory = (
            "Rule 6: A post-deployment verification report is archived after rollout.\n"
            "## Exception Process\nApproval requires signed authorization from CISO."
        )
        approval = (
            "Rule 2: Updates with kernel_touched are prohibited unless verified by "
            "the systems engineering team.\n"
            "## Exception Process\nSubmit a deviation request."
        )
        hard_block = (
            "Rule 4: Any device exhibiting a protocol_mismatch_flag is prohibited "
            "from automated updates.\n"
            "## Exception Process\nRequires signed authorization."
        )
        self.assertEqual(classify_policy_rule(advisory), "advisory")
        self.assertEqual(classify_policy_rule(approval), "human_approval")
        self.assertEqual(classify_policy_rule(hard_block), "hard_block")

    def test_policy_specialist_enforces_exact_site_criticality_scope(self) -> None:
        records, chunks = _siemens_corpus()
        backend = FakeBackend(chunks)
        upcoming = pd.DataFrame(
            [_upcoming_row(site_criticality="MEDIUM", protocol_mismatch_flag=1, kernel_touched=1)]
        )
        scores = pd.DataFrame([_score_row()])
        ml, _ = run_ml_specialist("UPC_00051", upcoming, scores)
        policy = run_policy_specialist(ml, records, backend)
        # Only MEDIUM-scoped FG-DOC-047 matches; HIGH-scoped FG-DOC-046 is excluded.
        self.assertEqual([m.doc_id for m in policy.matches], ["FG-DOC-047"])
        self.assertFalse(policy.hard_block)
        self.assertTrue(policy.requires_human_approval)
        self.assertIn("Exception Process", policy.matches[0].verbatim_text)

    def test_rag_specialist_refuses_moxa_with_zero_generator_calls(self) -> None:
        records, chunks = _siemens_corpus()
        backend = FakeBackend(chunks)
        upcoming = pd.DataFrame([_upcoming_row(deployment_id="UPC_00055", vendor_name="Moxa")])
        scores = pd.DataFrame([_score_row(deployment_id="UPC_00055")])
        ml, row = run_ml_specialist("UPC_00055", upcoming, scores)
        gen = FakeGenerator([])  # would raise if called even once

        rag = run_rag_specialist(ml, row, records, backend, generator=gen)
        self.assertEqual(rag.verdict, "insufficient_evidence")
        self.assertEqual(rag.refinement_hops, 0)
        self.assertEqual(len(gen.calls), 0)

    def test_rag_specialist_refines_once_on_covered_vendor_low_confidence(self) -> None:
        records, chunks = _siemens_corpus()
        first_only = [chunks[0]]  # only 1 chunk from 1 doc -> low_confidence

        def search_hook(query: str, doc_ids: frozenset[str], k: int):
            if "kernel rollback" in query:
                return [(chunks[0], 0.91), (chunks[1], 0.89), (chunks[2], 0.88)]
            return [(first_only[0], 0.87)] if "FG-DOC-001" in doc_ids else []

        backend = FakeBackend(chunks, search_hook=search_hook)
        upcoming = pd.DataFrame([_upcoming_row()])
        scores = pd.DataFrame([_score_row()])
        ml, row = run_ml_specialist("UPC_00051", upcoming, scores)
        gen = FakeGenerator(
            [
                # First refine reply intentionally violates no-ID rule -> triggers retry
                '{"refined_query": "Siemens UPC_00051 kernel", "reason": "add kernel"}',
                '{"refined_query": "Siemens PLC kernel rollback failures", "reason": "broaden to kernel advisories"}',
                (
                    "Historical Siemens PLC incidents show instability during kernel changes [FG-DOC-001] "
                    "and vendor advisories highlight similar patterns [FG-DOC-014]. "
                    "Verify lab rollback readiness before rollout."
                ),
            ]
        )

        rag = run_rag_specialist(ml, row, records, backend, generator=gen, enable_refinement=True)
        self.assertEqual(rag.refinement_hops, 1)
        self.assertEqual(len(rag.queries_run), 2)
        self.assertEqual(rag.verdict, "concern_found")
        self.assertEqual(rag.matched_chunks, 3)
        self.assertEqual(rag.distinct_docs, 2)
        self.assertIsNotNone(rag.explanation)
        self.assertIsNone(rag.withheld)


class CheckerAndOrchestratorTests(unittest.TestCase):
    def _dummy_ml(self, **overrides) -> MLAssessment:
        base = {
            "deployment_id": "UPC_00051",
            "site_id": "SITE_028",
            "vendor_name": "Siemens",
            "device_type": "PLC",
            "site_criticality": "MEDIUM",
            "prediction": "GO",
            "risk_band": "LOW",
            "probability": 0.08,
            "threshold": 0.19,
            "model_run": "2026-07-21T20:11:30Z",
            "unseen_categories": {},
            "active_flags": ["kernel_touched"],
            "context_block": "Vendor: Siemens\nActive Risk Flags: kernel_touched",
        }
        base.update(overrides)
        return MLAssessment(**base)

    def _dummy_policy(self, hard_block: bool = False, human_approval: bool = False) -> PolicyAssessment:
        matches = []
        if hard_block:
            matches.append(PolicyRuleMatch("FG-DOC-046", "FG-DOC-046_chunk_0", "HIGH", ["protocol_mismatch_flag"], "Rule", "hard_block"))
        if human_approval:
            matches.append(PolicyRuleMatch("FG-DOC-047", "FG-DOC-047_chunk_0", "MEDIUM", ["kernel_touched"], "Rule", "human_approval"))
        return PolicyAssessment("UPC_00051", "MEDIUM", matches, hard_block, human_approval, [])

    def test_checker_independently_catches_tampered_rag_verdict(self) -> None:
        ml = self._dummy_ml()
        # Self-reports concern_found, but carries zero raw evidence hits!
        tampered_rag = RAGAssessment(
            deployment_id="UPC_00051",
            verdict="concern_found",
            reasons=[],
            matched_chunks=5,
            distinct_docs=3,
            mean_score=0.9,
            grounded_flags=["kernel_touched"],
            queries_run=["q"],
            refinement_hops=0,
            evidence_hits=[],
            all_routes={},
            explanation="Looks risky [FG-DOC-001].",
        )
        gen = FakeGenerator([])  # agreement check must be skipped
        checker = run_checker(ml, tampered_rag, generator=gen)
        self.assertTrue(checker.ml_trusted)
        self.assertFalse(checker.rag_trusted)
        self.assertIsNone(checker.agree)
        self.assertEqual(len(gen.calls), 0)

    def test_checker_flags_ml_untrusted_on_unseen_categories(self) -> None:
        _, chunks = _siemens_corpus()
        hits = [Hit(chunks[0], 0.9, "evidence"), Hit(chunks[1], 0.88, "evidence"), Hit(chunks[2], 0.87, "evidence")]
        ml = self._dummy_ml(unseen_categories={"hardware_series": "NEW-9000"})
        rag = RAGAssessment(
            deployment_id="UPC_00051",
            verdict="concern_found",
            reasons=[],
            matched_chunks=3,
            distinct_docs=2,
            mean_score=0.88,
            grounded_flags=["kernel_touched"],
            queries_run=["q"],
            refinement_hops=0,
            evidence_hits=hits,
            all_routes={"evidence": hits},
            explanation="Siemens PLC history shows kernel instability [FG-DOC-001].",
            has_external_provenance=False,
        )
        gen = FakeGenerator(['{"agree": false, "reasoning": "ML predicts GO while historical evidence shows kernel failures."}'])
        checker = run_checker(ml, rag, generator=gen)
        self.assertFalse(checker.ml_trusted)
        self.assertTrue(checker.rag_trusted)
        self.assertFalse(checker.agree)
        self.assertFalse(checker.independent_corroboration)

    def test_checker_skips_agreement_on_no_flag_evidence(self) -> None:
        _, chunks = _siemens_corpus()
        hits = [Hit(chunks[0], 0.9, "evidence"), Hit(chunks[1], 0.88, "evidence"), Hit(chunks[2], 0.87, "evidence")]
        ml = self._dummy_ml(active_flags=[])
        rag = RAGAssessment(
            deployment_id="UPC_00052",
            verdict="no_flag_evidence",
            reasons=[],
            matched_chunks=3,
            distinct_docs=2,
            mean_score=0.88,
            grounded_flags=[],
            queries_run=["q"],
            refinement_hops=0,
            evidence_hits=hits,
            all_routes={"evidence": hits},
            explanation="No active flags are raised.",
        )
        gen = FakeGenerator([])
        checker = run_checker(ml, rag, generator=gen)
        self.assertTrue(checker.rag_trusted)
        self.assertIsNone(checker.agree)
        self.assertEqual(len(gen.calls), 0)

    def test_guard_checks_raise_orchestrator_error(self) -> None:
        with self.assertRaisesRegex(OrchestratorError, "Stopped before RAG"):
            guard_ml_ready(None)
        with self.assertRaisesRegex(OrchestratorError, "Stopped before Checker.*RAGAssessment"):
            guard_checker_ready(self._dummy_ml(), self._dummy_policy(), None)

    def test_decide_verdict_exhaustive_truth_table(self) -> None:
        clean_checker = CheckerAssessment("UPC_00051", True, [], True, [], True, "agree", False)

        # 1. ML NO_GO -> recommend_block
        v, _ = decide_verdict(self._dummy_ml(prediction="NO_GO"), self._dummy_policy(), clean_checker)
        self.assertEqual(v, "recommend_block")

        # 2. Policy hard_block even on ML GO -> recommend_block
        v, _ = decide_verdict(self._dummy_ml(prediction="GO"), self._dummy_policy(hard_block=True), clean_checker)
        self.assertEqual(v, "recommend_block")

        # 3. ML untrusted (OOD) on ML GO -> recommend_caution
        ml_ood_checker = CheckerAssessment("UPC_00051", False, ["unseen vendor"], True, [], True, "agree", False)
        v, _ = decide_verdict(self._dummy_ml(prediction="GO"), self._dummy_policy(), ml_ood_checker)
        self.assertEqual(v, "recommend_caution")

        # 4. RAG untrusted on ML GO -> recommend_caution
        rag_untrusted = CheckerAssessment("UPC_00051", True, [], False, ["no docs"], None, "no comparison", False)
        v, _ = decide_verdict(self._dummy_ml(prediction="GO"), self._dummy_policy(), rag_untrusted)
        self.assertEqual(v, "recommend_caution")

        # 5. Disagreement on ML GO -> recommend_caution
        disagree = CheckerAssessment("UPC_00051", True, [], True, [], False, "conflict", False)
        v, _ = decide_verdict(self._dummy_ml(prediction="GO"), self._dummy_policy(), disagree)
        self.assertEqual(v, "recommend_caution")

        # 6. Policy human approval on ML GO -> recommend_caution
        v, _ = decide_verdict(self._dummy_ml(prediction="GO"), self._dummy_policy(human_approval=True), clean_checker)
        self.assertEqual(v, "recommend_caution")

        # 7. Clean GO + trusted + agree + no blocking/approval policy -> recommend_deploy
        v, _ = decide_verdict(self._dummy_ml(prediction="GO"), self._dummy_policy(), clean_checker)
        self.assertEqual(v, "recommend_deploy")

    def test_orchestrator_moxa_go_routes_to_caution_and_moxa_nogo_blocks_with_ood_reasons(self) -> None:
        records, chunks = _siemens_corpus()
        backend = FakeBackend(chunks)
        upcoming = pd.DataFrame([_upcoming_row(deployment_id="UPC_00055", vendor_name="Moxa")])

        # Case A: Moxa scored GO (FirmGuard 0.50 threshold scenario) -> recommend_caution
        scores_go = pd.DataFrame(
            [
                _score_row(
                    deployment_id="UPC_00055",
                    risk_prediction="GO",
                    risk_band="MEDIUM",
                    risk_probability=0.3759,
                    unseen_categories='{"vendor_name":"Moxa","device_type":"EdgeAI-Node"}',
                )
            ]
        )
        gen = FakeGenerator(
            [
                # Only summary call should occur; 0 RAG calls, 0 Checker agreement calls!
                '{"summary": "The risk model saw an unseen vendor and the historical archive holds no matching Moxa records, leaving both signals unverified for automated release."}'
            ]
        )
        res_go = run_orchestrator(
            "UPC_00055", upcoming, scores_go, records, backend, generator=gen, threshold=0.50
        )
        self.assertEqual(res_go.verdict, "recommend_caution")
        self.assertFalse(res_go.checker.ml_trusted)
        self.assertFalse(res_go.checker.rag_trusted)
        self.assertIsNone(res_go.checker.agree)
        self.assertEqual(len(gen.calls), 1)  # summary only
        self.assertEqual(res_go.prompt_version, PROMPT_VERSION)
        self.assertIsNotNone(res_go.summary)

        # Case B: Moxa scored NO_GO (FirmAware 0.19 threshold) -> recommend_block with OOD visible
        scores_nogo = pd.DataFrame(
            [
                _score_row(
                    deployment_id="UPC_00055",
                    risk_prediction="NO_GO",
                    risk_band="HIGH",
                    risk_probability=0.3759,
                    unseen_categories='{"vendor_name":"Moxa"}',
                )
            ]
        )
        res_nogo = run_orchestrator(
            "UPC_00055", upcoming, scores_nogo, records, backend, generator=None, threshold=0.19
        )
        self.assertEqual(res_nogo.verdict, "recommend_block")
        self.assertFalse(res_nogo.checker.ml_trusted)
        self.assertFalse(res_nogo.checker.rag_trusted)
        self.assertIsNone(res_nogo.checker.agree)
        joined = " ".join(res_nogo.verdict_reasons)
        self.assertIn("NO_GO", joined)
        self.assertIn("Moxa", joined)

    def test_orchestrator_withholds_summary_with_numbers_or_policy_language(self) -> None:
        records, chunks = _siemens_corpus()
        backend = FakeBackend(chunks)
        upcoming = pd.DataFrame([_upcoming_row(site_criticality="LOW")])
        scores = pd.DataFrame([_score_row(risk_prediction="GO")])
        gen = FakeGenerator(
            [
                (
                    "Historical Siemens PLC incidents document kernel instability [FG-DOC-001] "
                    "and vendor advisories note similar failures [FG-DOC-014]. "
                    "Consider staging on a spare unit first."
                ),
                '{"agree": true, "reasoning": "Evidence aligns with low risk for this scope."}',
                # Violates prose contract: injects fabricated count 1300
                '{"summary": "Over 1300 historical cases confirm this deployment is safe."}',
            ]
        )
        res = run_orchestrator(
            "UPC_00051",
            upcoming,
            scores,
            records,
            backend,
            generator=gen,
            gate_config=GateConfig(),
        )
        self.assertEqual(res.verdict, "recommend_deploy")
        self.assertIsNone(res.summary)
        self.assertIn("standalone numbers", res.summary_withheld or "")

    def test_cli_assess_exits_not_run_when_inputs_missing(self) -> None:
        from firmaware.agents.__main__ import main

        with tempfile.TemporaryDirectory() as tmp:
            code = main(
                [
                    "assess",
                    "UPC_00051",
                    "--corpus",
                    str(Path(tmp) / "missing_corpus"),
                    "--upcoming",
                    str(Path(tmp) / "missing.csv"),
                    "--scores",
                    str(Path(tmp) / "scores.csv"),
                    "--no-generate",
                ]
            )
        self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
