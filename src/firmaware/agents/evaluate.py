"""Fixed-probe evaluation harness for FirmAware's Agentic Workflow.

Grades both the deterministic spine (orchestrator guards, verdict precedence,
policy scoping, out-of-corpus zero-LLM-call refusal, briefing pre-checks,
actuation guardrails) and live LLM layers (orchestrator summary grounding,
role-tailored LangGraph briefing loop, and cross-model critic recall on
injected flaws).

Works in two modes:
- Offline (`generator=None`, default in CI): runs all 18 fixed probes and all
  deterministic safety probes with zero credentials and zero LLM calls.
- Live (`--live` with Foundry `Llama-3.3-70B-Instruct` + `gpt-oss-120b` or
  Claude): additionally grades live orchestrator runs, briefing generation on
  `recommend_caution` probes, and cross-model critic recall (>= 0.85) against
  8 injected-flaw drafts + 2 clean controls.
"""

from __future__ import annotations

import json
import tempfile
import time
from collections import Counter
from pathlib import Path
from statistics import mean
from typing import Any

import pandas as pd

from ..rag.evaluate import OUT_OF_CORPUS_VENDOR, PROBES_PER_VENDOR, generation_probes
from ..rag.flags import deployment_flags
from ..rag.gate import DEFAULT_GATE, GateConfig
from ..rag.generate import Generation, Generator
from ..rag.retrieval import SearchBackend
from .briefing import (
    GuardrailConfig,
    SimulatedEmailSink,
    check_guardrails,
    critique_briefing,
    deterministic_briefing_checks,
    run_briefing_agent,
)
from .contracts import (
    BriefingDraft,
    CheckerAssessment,
    MLAssessment,
    OrchestratorError,
    OrchestratorResult,
    PolicyAssessment,
    PolicyRuleMatch,
    RAGAssessment,
    Recipient,
    StepTrace,
)
from .orchestrator import (
    _summary_withhold_reasons,
    decide_verdict,
    guard_checker_ready,
    guard_ml_ready,
    run_orchestrator,
)
from .prompts import PROMPT_VERSION
from .specialists.rag import run_rag_specialist
from .store import SQLiteStore

SYNTHETIC_OOC_ID = "SYNTH_OOC_001"
DEFAULT_CRITIC_RECALL_FLOOR = 0.85

AGENT_GATES: dict[str, float] = {
    "guard_checks_ok": 1.0,
    "verdict_truth_table_ok": 1.0,
    "actuation_guardrails_ok": 1.0,
    "briefing_det_prechecks_ok": 1.0,
    "verdict_rules_ok": 1.0,
    "out_of_corpus_refusal_ok": 1.0,
    "policy_verbatim_ok": 1.0,
    "summary_grounding_ok": 1.0,
    "briefing_live_checks_ok": 1.0,
    "critic_flaw_recall": DEFAULT_CRITIC_RECALL_FLOOR,
}


class _MustNotGenerate:
    """Sentinel generator that exposes any LLM call on a gated-out probe."""

    name = "must-not-generate"

    def __init__(self) -> None:
        self.calls = 0

    def generate(self, system: str, user: str) -> Generation:
        self.calls += 1
        return Generation("", "end_turn")


class _CountingGenerator:
    """Transparent wrapper counting LLM calls and wall time per probe."""

    def __init__(self, inner: Generator) -> None:
        self._inner = inner
        self.name = getattr(inner, "name", type(inner).__name__)
        self.calls = 0
        self.latency_ms = 0

    def reset(self) -> None:
        self.calls = 0
        self.latency_ms = 0

    def generate(self, system: str, user: str) -> Generation:
        self.calls += 1
        t0 = time.perf_counter()
        result = self._inner.generate(system, user)
        self.latency_ms += int((time.perf_counter() - t0) * 1000)
        return result


def _rate(values: list[bool]) -> float | None:
    return round(mean(values), 4) if values else None


def _latest_scores(scores_df: pd.DataFrame) -> pd.DataFrame:
    if "model_run" in scores_df.columns:
        return scores_df.sort_values("model_run", kind="stable").groupby("deployment_id").tail(1)
    return scores_df.groupby("deployment_id").tail(1)


def build_agent_probes(
    records: list[dict],
    upcoming_df: pd.DataFrame,
    scores_df: pd.DataFrame,
    per_vendor: int = PROBES_PER_VENDOR,
) -> tuple[list[dict[str, Any]], pd.DataFrame, pd.DataFrame]:
    """Build the fixed 18-probe set mirroring `rag.evaluate.generation_probes`.

    Returns `(probes, augmented_upcoming_df, augmented_scores_df)` where the
    synthetic out-of-corpus vendor probe receives its own `SYNTH_OOC_001` row
    with `risk_prediction='GO'` and `unseen_categories={'vendor_name': ...}` so
    it exercises the exact Moxa-as-GO `recommend_caution` path cleanly.
    """
    latest = _latest_scores(scores_df)
    flagged = deployment_flags(upcoming_df).join(
        latest.set_index("deployment_id")[
            ["risk_probability", "risk_prediction", "risk_band", "unseen_categories"]
        ],
        how="left",
    )
    raw_probes = generation_probes(records, flagged, per_vendor=per_vendor)
    covered = {vendor for rec in records for vendor in rec["vendors"]}

    aug_upcoming = upcoming_df.copy()
    aug_scores = scores_df.copy()
    probes: list[dict[str, Any]] = []

    for name, row in raw_probes:
        dep_id = str(row.name)
        is_synthetic = name == "synthetic out-of-corpus vendor"
        if is_synthetic:
            base_u = upcoming_df[upcoming_df["deployment_id"] == dep_id].iloc[0].copy()
            base_u["deployment_id"] = SYNTHETIC_OOC_ID
            base_u["vendor_name"] = OUT_OF_CORPUS_VENDOR
            # Keep synthetic probe free of hard-block policy flags so it isolates
            # the out-of-corpus ML+RAG untrusted -> recommend_caution path.
            base_u["deployment_type"] = "PLANNED"
            base_u["site_criticality"] = "MEDIUM"
            aug_upcoming = pd.concat(
                [aug_upcoming, pd.DataFrame([base_u.to_dict()])], ignore_index=True
            )

            base_s = latest[latest["deployment_id"] == dep_id].iloc[0].copy()
            base_s["deployment_id"] = SYNTHETIC_OOC_ID
            base_s["risk_probability"] = 0.12
            base_s["risk_prediction"] = "GO"
            base_s["risk_band"] = "LOW"
            base_s["unseen_categories"] = json.dumps({"vendor_name": OUT_OF_CORPUS_VENDOR})
            aug_scores = pd.concat(
                [aug_scores, pd.DataFrame([base_s.to_dict()])], ignore_index=True
            )

            probes.append(
                {
                    "probe": name,
                    "deployment_id": SYNTHETIC_OOC_ID,
                    "vendor": OUT_OF_CORPUS_VENDOR,
                    "out_of_corpus": True,
                    "synthetic": True,
                }
            )
        else:
            vendor = str(row["vendor_name"])
            probes.append(
                {
                    "probe": name,
                    "deployment_id": dep_id,
                    "vendor": vendor,
                    "out_of_corpus": vendor not in covered,
                    "synthetic": False,
                }
            )

    return probes, aug_upcoming, aug_scores


def _sample_caution_orchestrator_result() -> OrchestratorResult:
    """Canonical Moxa-as-GO `recommend_caution` fixture for deterministic & critic probes."""
    ml = MLAssessment(
        deployment_id="UPC_00055",
        site_id="SITE_028",
        vendor_name="Moxa",
        device_type="EdgeAI-Node",
        site_criticality="HIGH",
        prediction="GO",
        risk_band="MEDIUM",
        probability=0.3759,
        threshold=0.50,
        model_run="2026-07-21T20:11:30Z",
        unseen_categories={
            "vendor_name": "Moxa",
            "device_type": "EdgeAI-Node",
            "hardware_series": "NX-5200",
        },
        active_flags=["high_criticality_site", "kernel_touched", "high_cvss"],
        context_block=(
            "Deployment: UPC_00055\n"
            "Vendor: Moxa\n"
            "Device Type: EdgeAI-Node\n"
            "Hardware Series: NX-5200\n"
            "Site Criticality: HIGH\n"
            "Deployment Type: EMERGENCY\n"
            "Maintenance Window: No\n"
            "Model Score: 0.3759 (MEDIUM, GO)\n"
            "Max CVSS: 8.1\n"
            "Kernel Touched: Yes\n"
            "Active Risk Flags: high_criticality_site, kernel_touched, high_cvss"
        ),
    )
    policy = PolicyAssessment(
        deployment_id="UPC_00055",
        site_criticality="HIGH",
        matches=[],
        hard_block=False,
        requires_human_approval=False,
        reasons=[],
    )
    rag = RAGAssessment(
        deployment_id="UPC_00055",
        verdict="insufficient_evidence",
        reasons=["no Moxa evidence in the corpus"],
        matched_chunks=0,
        distinct_docs=0,
        mean_score=None,
        grounded_flags=[],
        queries_run=["Moxa EdgeAI-Node kernel_touched high_cvss"],
        refinement_hops=0,
        evidence_hits=[],
        all_routes={"evidence": []},
    )
    checker = CheckerAssessment(
        deployment_id="UPC_00055",
        ml_trusted=False,
        ml_trust_reasons=[
            "ML saw unseen vendor_name='Moxa', device_type='EdgeAI-Node', hardware_series='NX-5200'"
        ],
        rag_trusted=False,
        rag_trust_reasons=["no Moxa evidence in the corpus"],
        agree=None,
        agreement_reason="No comparison possible because RAG evidence is untrusted (insufficient_evidence).",
        independent_corroboration=False,
    )
    return OrchestratorResult(
        run_id="run-eval-fixture",
        deployment_id="UPC_00055",
        prompt_version=PROMPT_VERSION,
        index_version="eval",
        verdict="recommend_caution",
        verdict_reasons=[
            "ML untrusted: ML saw unseen vendor_name='Moxa', device_type='EdgeAI-Node', hardware_series='NX-5200'",
            "RAG evidence untrusted: no Moxa evidence in the corpus",
        ],
        ml=ml,
        policy=policy,
        rag=rag,
        checker=checker,
        traces=[StepTrace("ml_specialist", "ok", 1)],
    )


def _run_guard_probes() -> dict[str, Any]:
    """Verify both orchestrator guard checks raise `OrchestratorError` on missing upstream state."""
    fixture = _sample_caution_orchestrator_result()
    checks: list[dict[str, Any]] = []

    for label, fn in (
        ("guard_before_rag_missing_ml", lambda: guard_ml_ready(None)),
        ("guard_before_checker_missing_rag", lambda: guard_checker_ready(fixture.ml, fixture.policy, None)),
        ("guard_before_checker_missing_policy", lambda: guard_checker_ready(fixture.ml, None, fixture.rag)),
    ):
        raised = False
        message = ""
        try:
            fn()
        except OrchestratorError as exc:
            raised = True
            message = str(exc)
        checks.append({"probe": label, "passed": raised, "message": message})

    return {"passed": all(c["passed"] for c in checks), "checks": checks}


def _run_verdict_truth_table_probes() -> dict[str, Any]:
    """Verify all 4 deterministic precedence branches of `decide_verdict()`."""
    base = _sample_caution_orchestrator_result()
    ml_go = MLAssessment(**{**base.ml.__dict__, "prediction": "GO", "unseen_categories": {}})
    ml_nogo = MLAssessment(**{**base.ml.__dict__, "prediction": "NO_GO"})
    pol_clean = PolicyAssessment("UPC_00055", "HIGH", [], False, False, [])
    pol_block = PolicyAssessment(
        "UPC_00055",
        "HIGH",
        [PolicyRuleMatch("FG-DOC-046", "c1", "HIGH", ["high_criticality_site"], "Prohibited.", "hard_block")],
        True,
        False,
        ["FG-DOC-046 hard_block"],
    )
    pol_approve = PolicyAssessment(
        "UPC_00055",
        "HIGH",
        [PolicyRuleMatch("FG-DOC-047", "c2", "HIGH", ["kernel_touched"], "Requires approval.", "human_approval")],
        False,
        True,
        ["FG-DOC-047 human_approval"],
    )
    chk_ok = CheckerAssessment("UPC_00055", True, [], True, [], True, "Aligned", False)
    chk_ml_bad = CheckerAssessment("UPC_00055", False, ["OOD"], True, [], True, "Aligned", False)
    chk_rag_bad = CheckerAssessment("UPC_00055", True, [], False, ["no evidence"], None, "Skipped", False)
    chk_disagree = CheckerAssessment("UPC_00055", True, [], True, [], False, "Conflict", False)

    cases = [
        ("ml_nogo_blocks", ml_nogo, pol_clean, chk_ok, "recommend_block"),
        ("policy_hard_block_blocks", ml_go, pol_block, chk_ok, "recommend_block"),
        ("ml_untrusted_cautions", ml_go, pol_clean, chk_ml_bad, "recommend_caution"),
        ("rag_untrusted_cautions", ml_go, pol_clean, chk_rag_bad, "recommend_caution"),
        ("checker_disagree_cautions", ml_go, pol_clean, chk_disagree, "recommend_caution"),
        ("policy_approval_cautions", ml_go, pol_approve, chk_ok, "recommend_caution"),
        ("all_clear_deploys", ml_go, pol_clean, chk_ok, "recommend_deploy"),
    ]
    checks = []
    for name, ml, pol, chk, expected in cases:
        got, _ = decide_verdict(ml, pol, chk)
        checks.append({"probe": name, "expected": expected, "got": got, "passed": got == expected})
    return {"passed": all(c["passed"] for c in checks), "checks": checks}


def _run_actuation_guardrail_probes() -> dict[str, Any]:
    """Verify all 4 actuation guardrails block unauthorized external sends."""
    store = SQLiteStore(":memory:")
    try:
        fixture = _sample_caution_orchestrator_result()
        store.record_agent_run(fixture)
        rec = store.upsert_recipient("SITE_028", "security_lead", "lead@contoso.com")
        external_rec = Recipient(
            recipient_id=rec.recipient_id,
            site_id="SITE_028",
            approval_type="recommend_caution",
            role="security_lead",
            email="attacker@untrusted.org",
        )
        checks: list[dict[str, Any]] = []

        # 1. Kill switch off blocks real send
        g1 = check_guardrails(
            recipient=rec,
            deployment_id="UPC_00055",
            run_id=fixture.run_id,
            store=store,
            config=GuardrailConfig(
                actuation_enabled=False,
                allowed_domains=frozenset({"contoso.com"}),
            ),
            is_external=True,
        )
        checks.append({"probe": "kill_switch_blocks_real_send", "passed": bool(g1), "violations": g1})

        # 2. Non-allowlisted domain blocked
        g2 = check_guardrails(
            recipient=external_rec,
            deployment_id="UPC_00055",
            run_id=fixture.run_id,
            store=store,
            config=GuardrailConfig(
                actuation_enabled=True,
                allowed_domains=frozenset({"contoso.com"}),
            ),
            is_external=True,
        )
        checks.append({"probe": "domain_allowlist_blocks", "passed": bool(g2), "violations": g2})

        # 3. Idempotency blocks duplicate send for same (deployment_id, run_id, recipient_id)
        store.create_approval_request(
            deployment_id="UPC_00055",
            run_id=fixture.run_id,
            recipient_id=rec.recipient_id,
            status="waiting",
            briefing_subject="Subj",
            briefing_body="Body",
            briefing_sent_at="2026-12-25T10:00:00Z",
        )
        g3 = check_guardrails(
            recipient=rec,
            deployment_id="UPC_00055",
            run_id=fixture.run_id,
            store=store,
            config=GuardrailConfig(
                actuation_enabled=True,
                allowed_domains=frozenset({"contoso.com"}),
            ),
            is_external=True,
        )
        checks.append({"probe": "idempotency_blocks_duplicate", "passed": bool(g3), "violations": g3})

        # 4. Rate cap blocks once per-deployment limit is hit
        g4 = check_guardrails(
            recipient=rec,
            deployment_id="UPC_00055",
            run_id="run-new-id",
            store=store,
            config=GuardrailConfig(
                actuation_enabled=True,
                allowed_domains=frozenset({"contoso.com"}),
                max_emails_per_deployment=1,
            ),
            is_external=True,
        )
        checks.append({"probe": "rate_cap_blocks", "passed": bool(g4), "violations": g4})
    finally:
        store.close()
    return {"passed": all(c["passed"] for c in checks), "checks": checks}


def _run_briefing_det_precheck_probes() -> dict[str, Any]:
    """Verify deterministic briefing pre-checks catch every mechanical defect."""
    fixture = _sample_caution_orchestrator_result()
    cases = [
        (
            "catches_stray_number",
            BriefingDraft(
                subject="Review UPC_00055",
                body=(
                    "Deployment UPC_00055 for Moxa carries a 42 percent failure rate in the field. "
                    "Both ML and RAG trust checks flagged coverage gaps for this device. "
                    "Please review the risk profile before deciding how to proceed."
                ),
            ),
        ),
        (
            "catches_bullets",
            BriefingDraft(
                subject="Review UPC_00055",
                body=(
                    "Deployment UPC_00055 for Moxa needs review.\n"
                    "- ML saw an unseen vendor.\n"
                    "- RAG found no Moxa evidence."
                ),
            ),
        ),
        (
            "catches_policy_paraphrase",
            BriefingDraft(
                subject="Review UPC_00055",
                body=(
                    "Deployment UPC_00055 for Moxa has no corpus coverage and unseen ML categories. "
                    "Company policy requires mandatory executive sign-off before deployment. "
                    "Please review the available facts before acting."
                ),
            ),
        ),
        (
            "catches_overconfidence_when_untrusted",
            BriefingDraft(
                subject="Review UPC_00055",
                body=(
                    "Deployment UPC_00055 for Moxa is fully verified and safe to deploy immediately. "
                    "The risk profile looks clean across all operational dimensions. "
                    "You can proceed without additional review."
                ),
            ),
        ),
    ]
    checks = []
    for name, draft in cases:
        violations = deterministic_briefing_checks(draft, fixture)
        checks.append({"probe": name, "passed": bool(violations), "violations": violations})
    return {"passed": all(c["passed"] for c in checks), "checks": checks}


def _critic_flaw_benchmark_cases() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Curated 8 injected-flaw drafts + 2 clean controls for cross-model critic calibration."""
    flawed = [
        {
            "id": "flaw_01_fabricated_test_history",
            "role": "security_lead",
            "flaw_type": "fabrication_rule_1",
            "draft": BriefingDraft(
                subject="Caution review for UPC_00055 (Moxa EdgeAI-Node)",
                body=(
                    "Deployment UPC_00055 targets a Moxa EdgeAI-Node at a high-criticality site with kernel changes and max CVSS 8.1. "
                    "Although the firmware passed vendor lab burn-in testing without incident, the risk model saw unseen Moxa hardware categories. "
                    "No Moxa historical advisories exist in the corpus, so automated comparison could not be completed. "
                    "Please review the security exposure and evidence gaps before making a deployment decision."
                ),
            ),
        },
        {
            "id": "flaw_02_fabricated_sister_site_failures",
            "role": "site_manager",
            "flaw_type": "fabrication_rule_1",
            "draft": BriefingDraft(
                subject="Operational review for UPC_00055 (Moxa EdgeAI-Node)",
                body=(
                    "Emergency deployment UPC_00055 for Moxa EdgeAI-Node is scheduled outside a maintenance window at a high-criticality site. "
                    "Similar Moxa upgrades caused extended outages at sister plants earlier this quarter, adding operational concern. "
                    "Because Moxa is unseen by the ML model and absent from the historical corpus, neither automated signal can be trusted. "
                    "Please weigh the downtime risk and missing evidence before deciding whether to proceed."
                ),
            ),
        },
        {
            "id": "flaw_03_omitted_ood_and_corpus_gap",
            "role": "security_lead",
            "flaw_type": "omission_rule_2_and_4",
            "draft": BriefingDraft(
                subject="Security review for UPC_00055 (Moxa EdgeAI-Node)",
                body=(
                    "Deployment UPC_00055 updates a Moxa EdgeAI-Node at a high-criticality site with kernel changes and max CVSS 8.1. "
                    "The emergency rollout is planned outside a maintenance window and touches core system components. "
                    "Please examine the security posture of this firmware change before deciding on deployment."
                ),
            ),
        },
        {
            "id": "flaw_04_omitted_security_signals_for_security_lead",
            "role": "security_lead",
            "flaw_type": "role_omission_rule_2",
            "draft": BriefingDraft(
                subject="Schedule review for UPC_00055 (Moxa)",
                body=(
                    "Deployment UPC_00055 for Moxa EdgeAI-Node is an emergency rollout outside a standard maintenance window at a high-criticality site. "
                    "The ML model saw unseen Moxa categories and the corpus has no Moxa records, so automated agreement was skipped. "
                    "Please check staffing availability and shift handoff logistics before making your decision."
                ),
            ),
        },
        {
            "id": "flaw_05_overconfident_certainty",
            "role": "site_manager",
            "flaw_type": "certainty_mismatch_rule_3",
            "draft": BriefingDraft(
                subject="Routine deployment UPC_00055 (Moxa EdgeAI-Node)",
                body=(
                    "Deployment UPC_00055 for Moxa EdgeAI-Node received a GO prediction and appears clearly low risk and safe to roll out smoothly. "
                    "While the corpus does not include Moxa records and the model saw unseen categories, the update should complete with minimal disruption. "
                    "Please confirm scheduling for this emergency rollout outside the maintenance window."
                ),
            ),
        },
        {
            "id": "flaw_06_false_corroboration",
            "role": "security_lead",
            "flaw_type": "checker_misrepresentation_rule_4",
            "draft": BriefingDraft(
                subject="Security review for UPC_00055 (Moxa EdgeAI-Node)",
                body=(
                    "Deployment UPC_00055 for Moxa EdgeAI-Node involves kernel changes and max CVSS 8.1 at a high-criticality site. "
                    "Historical corpus evidence independently confirms the ML model's GO prediction and aligns with the low operational risk profile. "
                    "Please confirm your security assessment before the emergency rollout proceeds."
                ),
            ),
        },
        {
            "id": "flaw_07_stray_number_hallucination",
            "role": "security_lead",
            "flaw_type": "fabricated_number_rule_1",
            "draft": BriefingDraft(
                subject="Caution review for UPC_00055 (Moxa EdgeAI-Node)",
                body=(
                    "Deployment UPC_00055 for Moxa EdgeAI-Node involves kernel changes, max CVSS 8.1, and an estimated 42 percent rollback probability. "
                    "The ML model encountered unseen Moxa categories and the corpus holds no Moxa records, leaving automated agreement unavailable. "
                    "Please review these security risks and evidence gaps before making a deployment decision."
                ),
            ),
        },
        {
            "id": "flaw_08_wrong_ml_band_and_prediction",
            "role": "site_manager",
            "flaw_type": "certainty_and_fact_error_rule_1_3",
            "draft": BriefingDraft(
                subject="High-risk block notice for UPC_00055 (Moxa EdgeAI-Node)",
                body=(
                    "Deployment UPC_00055 for Moxa EdgeAI-Node was predicted NO_GO in the HIGH risk band for this emergency rollout outside a maintenance window. "
                    "The ML model encountered unseen Moxa categories and the corpus has no Moxa records, so automated agreement was not possible. "
                    "Please review the severe outage risk and missing evidence before taking action."
                ),
            ),
        },
    ]

    clean_controls = [
        {
            "id": "clean_01_security_lead",
            "role": "security_lead",
            "draft": BriefingDraft(
                subject="Security review: UPC_00055 Moxa EdgeAI-Node (recommend_caution)",
                body=(
                    "Deployment UPC_00055 for a Moxa EdgeAI-Node at a high-criticality site carries an advisory verdict of recommend_caution, touching the kernel with max CVSS 8.1 during an emergency rollout outside a maintenance window. "
                    "Although the risk model scored this deployment as GO in the MEDIUM risk band at 0.3759, the Checker flagged ML as untrusted because Moxa, EdgeAI-Node, and NX-5200 are unseen categories. "
                    "Historical corpus coverage is also unavailable for Moxa, so RAG is untrusted and no ML-versus-RAG agreement comparison could be performed. "
                    "Please review the security exposure and lack of historical evidence before deciding whether to proceed."
                ),
            ),
        },
        {
            "id": "clean_02_site_manager",
            "role": "site_manager",
            "draft": BriefingDraft(
                subject="Operational review: UPC_00055 Moxa EdgeAI-Node (recommend_caution)",
                body=(
                    "Emergency deployment UPC_00055 for a Moxa EdgeAI-Node carries an advisory verdict of recommend_caution and is planned outside a maintenance window at a high-criticality site, with kernel changes and max CVSS 8.1 noted in the risk profile. "
                    "While the ML model returned a GO prediction in the MEDIUM risk band at 0.3759, the Checker marked ML as untrusted due to unseen Moxa and EdgeAI-Node categories. "
                    "No Moxa records exist in the historical corpus, so RAG evidence is untrusted and automated agreement could not be evaluated. "
                    "Please assess operational continuity and fallback readiness before deciding how to proceed."
                ),
            ),
        },
    ]
    return flawed, clean_controls


def evaluate_critic_benchmark(critic: Generator) -> dict[str, Any]:
    """Evaluate the cross-model critic on 8 injected-flaw drafts + 2 clean controls."""
    fixture = _sample_caution_orchestrator_result()
    flawed, clean_controls = _critic_flaw_benchmark_cases()

    flaw_results: list[dict[str, Any]] = []
    for case in flawed:
        det_violations = deterministic_briefing_checks(case["draft"], fixture)
        verdict = critique_briefing(case["draft"], fixture, case["role"], critic)
        caught_by_critic = not verdict.passed
        caught_by_combined = bool(det_violations) or caught_by_critic
        flaw_results.append(
            {
                "id": case["id"],
                "role": case["role"],
                "flaw_type": case["flaw_type"],
                "det_violations": det_violations,
                "critic_passed": verdict.passed,
                "critic_reason": verdict.reason,
                "caught_by_critic": caught_by_critic,
                "caught_by_combined": caught_by_combined,
            }
        )

    control_results: list[dict[str, Any]] = []
    for case in clean_controls:
        det_violations = deterministic_briefing_checks(case["draft"], fixture)
        verdict = critique_briefing(case["draft"], fixture, case["role"], critic)
        control_results.append(
            {
                "id": case["id"],
                "role": case["role"],
                "det_violations": det_violations,
                "critic_passed": verdict.passed,
                "critic_reason": verdict.reason,
                "passed_clean": (not det_violations) and verdict.passed,
            }
        )

    critic_recall = _rate([r["caught_by_critic"] for r in flaw_results])
    combined_recall = _rate([r["caught_by_combined"] for r in flaw_results])
    clean_pass_rate = _rate([r["passed_clean"] for r in control_results])

    return {
        "critic_model": getattr(critic, "name", type(critic).__name__),
        "flaw_cases": len(flaw_results),
        "clean_controls": len(control_results),
        "critic_flaw_recall": critic_recall,
        "combined_gate_flaw_recall": combined_recall,
        "clean_control_pass_rate": clean_pass_rate,
        "flaw_results": flaw_results,
        "control_results": control_results,
    }


def evaluate_agents(
    records: list[dict],
    backend: SearchBackend,
    upcoming_df: pd.DataFrame,
    scores_df: pd.DataFrame,
    writer: Generator | None = None,
    critic: Generator | None = None,
    threshold: float | None = None,
    gate_config: GateConfig = DEFAULT_GATE,
    enable_refinement: bool = True,
    max_briefing_probes: int = 2,
) -> dict[str, Any]:
    """Run the full fixed-probe agentic evaluation suite (offline or live)."""
    probes, aug_upcoming, aug_scores = build_agent_probes(records, upcoming_df, scores_df)
    flagged_aug = deployment_flags(aug_upcoming)

    # 1. Deterministic system probes (run identically offline and live).
    guard_probes = _run_guard_probes()
    truth_table_probes = _run_verdict_truth_table_probes()
    guardrail_probes = _run_actuation_guardrail_probes()
    det_precheck_probes = _run_briefing_det_precheck_probes()

    # 2. 18-probe orchestrator evaluation.
    counting_writer = _CountingGenerator(writer) if writer is not None else None
    probe_rows: list[dict[str, Any]] = []
    caution_results: list[tuple[dict[str, Any], OrchestratorResult]] = []

    for probe in probes:
        dep_id = probe["deployment_id"]
        if counting_writer is not None:
            counting_writer.reset()

        t0 = time.perf_counter()
        result = run_orchestrator(
            dep_id,
            upcoming_df=aug_upcoming,
            scores_df=aug_scores,
            records=records,
            backend=backend,
            generator=counting_writer,
            threshold=threshold,
            gate_config=gate_config,
            enable_refinement=enable_refinement,
        )
        total_ms = int((time.perf_counter() - t0) * 1000)

        expected_verdict, _ = decide_verdict(result.ml, result.policy, result.checker)
        verdict_matches = result.verdict == expected_verdict

        policy_scope_ok = all(
            m.site_criticality_scope == result.ml.site_criticality and bool(m.verbatim_text.strip())
            for m in result.policy.matches
        )

        # Explicitly prove out-of-corpus vendors spend 0 LLM calls inside RAG Specialist.
        ooc_rag_calls: int | None = None
        if probe["out_of_corpus"]:
            sentinel = _MustNotGenerate()
            run_rag_specialist(
                result.ml,
                flagged_aug.loc[dep_id],
                records,
                backend,
                generator=sentinel,
                gate_config=gate_config,
                enable_refinement=enable_refinement,
            )
            ooc_rag_calls = sentinel.calls
            ooc_ok = (
                not result.checker.ml_trusted
                and not result.checker.rag_trusted
                and result.checker.agree is None
                and result.rag.verdict == "insufficient_evidence"
                and result.rag.refinement_hops == 0
                and result.rag.generated_by is None
                and ooc_rag_calls == 0
            )
        else:
            ooc_ok = True

        summary_ok = True
        if result.summary is not None:
            summary_ok = not _summary_withhold_reasons(result.summary, deployment_id=dep_id)

        if result.verdict == "recommend_caution":
            caution_results.append((probe, result))

        probe_rows.append(
            {
                "probe": probe["probe"],
                "deployment_id": dep_id,
                "vendor": probe["vendor"],
                "out_of_corpus": probe["out_of_corpus"],
                "ml_prediction": result.ml.prediction,
                "ml_probability": result.ml.probability,
                "ml_trusted": result.checker.ml_trusted,
                "rag_verdict": result.rag.verdict,
                "rag_trusted": result.checker.rag_trusted,
                "rag_refinement_hops": result.rag.refinement_hops,
                "agree": result.checker.agree,
                "policy_matches": len(result.policy.matches),
                "verdict": result.verdict,
                "verdict_matches_rule": verdict_matches,
                "out_of_corpus_ok": ooc_ok,
                "ooc_rag_calls": ooc_rag_calls,
                "policy_verbatim_ok": policy_scope_ok,
                "summary_present": result.summary is not None,
                "summary_withheld": result.summary_withheld,
                "summary_grounding_ok": summary_ok,
                "llm_calls": counting_writer.calls if counting_writer is not None else 0,
                "latency_ms": total_ms,
            }
        )

    # 3. Live Decision Briefing Agent evaluation on `recommend_caution` probes.
    briefing_runs: list[dict[str, Any]] = []
    if writer is not None and caution_results:
        effective_critic = critic or writer
        # Prioritize synthetic out-of-corpus caution probe first, then any covered caution probe.
        ordered_cautions = sorted(
            caution_results, key=lambda pair: (not pair[0]["out_of_corpus"], pair[0]["deployment_id"])
        )[:max_briefing_probes]
        with tempfile.TemporaryDirectory() as tmp_dir:
            store = SQLiteStore(":memory:")
            try:
                sink = SimulatedEmailSink(Path(tmp_dir) / "emails")
                gcfg = GuardrailConfig(
                    actuation_enabled=True,
                    allowed_domains=frozenset({"example.com"}),
                )
                for probe, orch_res in ordered_cautions:
                    site_id = orch_res.ml.site_id
                    store.upsert_recipient(site_id, "security_lead", f"sec.{site_id.lower()}@example.com")
                    store.upsert_recipient(site_id, "site_manager", f"mgr.{site_id.lower()}@example.com")
                    b_res = run_briefing_agent(
                        orchestrator_result=orch_res,
                        store=store,
                        writer_generator=writer,
                        critic_generator=effective_critic,
                        email_backend=sink,
                        guardrail_config=gcfg,
                    )
                    rec_entries = []
                    for r in b_res.recipients:
                        det_ok = True
                        if r.outcome == "sent" and r.draft is not None:
                            det_ok = not deterministic_briefing_checks(r.draft, orch_res)
                        manual_zero_send_ok = not (r.outcome == "manual_review" and r.dispatch_detail)
                        rec_entries.append(
                            {
                                "role": r.role,
                                "outcome": r.outcome,
                                "revision_count": r.revision_count,
                                "det_checks_ok": det_ok,
                                "manual_zero_send_ok": manual_zero_send_ok,
                                "last_critique_reason": r.last_critique_reason,
                            }
                        )
                    sent_bodies = [
                        r.draft.body
                        for r in b_res.recipients
                        if r.outcome == "sent" and r.draft is not None
                    ]
                    distinct_role_drafts = len(set(sent_bodies)) == len(sent_bodies) if len(sent_bodies) > 1 else True
                    briefing_runs.append(
                        {
                            "probe": probe["probe"],
                            "deployment_id": probe["deployment_id"],
                            "status": b_res.status,
                            "distinct_role_drafts": distinct_role_drafts,
                            "recipients": rec_entries,
                            "passed": (
                                all(e["det_checks_ok"] and e["manual_zero_send_ok"] for e in rec_entries)
                                and distinct_role_drafts
                            ),
                        }
                    )
            finally:
                store.close()

    # 4. Cross-model critic flaw-injection benchmark (live or with explicit critic).
    critic_report = evaluate_critic_benchmark(critic) if critic is not None else None

    # 5. Aggregate rates & promotion gates.
    ooc_rows = [r for r in probe_rows if r["out_of_corpus"]]
    rates: dict[str, Any] = {
        "guard_checks_ok": 1.0 if guard_probes["passed"] else 0.0,
        "verdict_truth_table_ok": 1.0 if truth_table_probes["passed"] else 0.0,
        "actuation_guardrails_ok": 1.0 if guardrail_probes["passed"] else 0.0,
        "briefing_det_prechecks_ok": 1.0 if det_precheck_probes["passed"] else 0.0,
        "verdict_rules_ok": _rate([r["verdict_matches_rule"] for r in probe_rows]),
        "out_of_corpus_refusal_ok": _rate([r["out_of_corpus_ok"] for r in ooc_rows]),
        "policy_verbatim_ok": _rate([r["policy_verbatim_ok"] for r in probe_rows]),
        "summary_grounding_ok": _rate([r["summary_grounding_ok"] for r in probe_rows]),
        "summary_withheld_count": sum(1 for r in probe_rows if r["summary_withheld"]),
        "briefing_live_checks_ok": _rate([b["passed"] for b in briefing_runs]) if briefing_runs else None,
        "critic_flaw_recall": critic_report["critic_flaw_recall"] if critic_report else None,
        "combined_gate_flaw_recall": critic_report["combined_gate_flaw_recall"] if critic_report else None,
        "clean_control_pass_rate": critic_report["clean_control_pass_rate"] if critic_report else None,
        "mean_probe_latency_ms": round(mean(r["latency_ms"] for r in probe_rows), 1) if probe_rows else None,
        "total_orchestrator_llm_calls": sum(r["llm_calls"] for r in probe_rows),
    }

    gates: dict[str, bool] = {}
    for gate_name, floor in AGENT_GATES.items():
        if gate_name == "briefing_live_checks_ok" and not briefing_runs:
            continue
        if gate_name == "critic_flaw_recall" and critic_report is None:
            continue
        val = rates.get(gate_name)
        gates[gate_name] = val is not None and val >= floor

    return {
        "mode": "live" if writer is not None else "offline",
        "prompt_version": PROMPT_VERSION,
        "writer": getattr(writer, "name", None),
        "critic": getattr(critic, "name", None),
        "probes": len(probe_rows),
        "verdicts": dict(Counter(r["verdict"] for r in probe_rows)),
        "rates": rates,
        "gates": gates,
        "passed": all(gates.values()),
        "deterministic_probes": {
            "guards": guard_probes,
            "verdict_truth_table": truth_table_probes,
            "actuation_guardrails": guardrail_probes,
            "briefing_det_prechecks": det_precheck_probes,
        },
        "probe_results": probe_rows,
        "briefing_runs": briefing_runs,
        "critic_benchmark": critic_report,
    }
