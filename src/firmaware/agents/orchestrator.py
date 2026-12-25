"""Plain-Python Assessment Orchestrator with explicit guard checks and deterministic verdict.

FirmGuard S18 proved that a fixed sequential pipeline (ML -> Policy -> RAG ->
Checker) does not earn a graph framework; its real value was the two guard
checks protecting downstream steps from missing upstream state. Those guards
live here as explicit Python assertions raising `OrchestratorError`.
"""

from __future__ import annotations

import re
import time
import uuid

import pandas as pd

from ..rag.gate import DEFAULT_GATE, GateConfig
from ..rag.generate import EVIDENCE_LABEL, POLICY_LANGUAGE, Generator, _number_tokens
from ..rag.retrieval import SearchBackend
from .checker import run_checker
from .contracts import (
    CheckerAssessment,
    MLAssessment,
    OrchestratorError,
    OrchestratorResult,
    PolicyAssessment,
    RAGAssessment,
    StepTrace,
    Verdict,
)
from .prompts import ORCHESTRATOR_SUMMARY_PROMPT, PROMPT_VERSION
from .specialists.ml import run_ml_specialist
from .specialists.policy import run_policy_specialist
from .specialists.rag import run_rag_specialist
from .structured import generate_structured


def guard_ml_ready(ml: MLAssessment | None) -> None:
    """Guard 1: verify ML produced a valid assessment before Policy or RAG runs."""
    if ml is None or not ml.deployment_id or not ml.vendor_name:
        raise OrchestratorError(
            "Stopped before RAG: missing MLAssessment. ML Specialist must run first."
        )


def guard_checker_ready(
    ml: MLAssessment | None,
    policy: PolicyAssessment | None,
    rag: RAGAssessment | None,
) -> None:
    """Guard 2: verify ML, Policy, and RAG results exist before the Checker runs."""
    missing = [
        name
        for name, value in (("MLAssessment", ml), ("PolicyAssessment", policy), ("RAGAssessment", rag))
        if value is None
    ]
    if missing:
        raise OrchestratorError(
            f"Stopped before Checker: missing {', '.join(missing)}. "
            "All upstream specialists must complete before validation."
        )


def decide_verdict(
    ml: MLAssessment,
    policy: PolicyAssessment,
    checker: CheckerAssessment,
) -> tuple[Verdict, list[str]]:
    """Deterministic advisory verdict rules, evaluated in strict priority order.

    Never delegated to an LLM. Every active safety signal is recorded in
    `reasons` even when an earlier hard stop determines the verdict, so
    operators never lose visibility into OOD or missing-corpus warnings.
    """
    reasons: list[str] = []
    if ml.prediction == "NO_GO":
        reasons.append(f"ML predicted NO_GO ({ml.risk_band}, probability {ml.probability:.4f})")
    if policy.hard_block:
        block_docs = ", ".join(m.doc_id for m in policy.matches if m.severity == "hard_block")
        reasons.append(f"Policy hard block triggered ({block_docs})")
    if not checker.ml_trusted:
        reasons.append("ML untrusted: " + "; ".join(checker.ml_trust_reasons))
    if not checker.rag_trusted:
        reasons.append("RAG evidence untrusted: " + "; ".join(checker.rag_trust_reasons))
    if checker.agree is False:
        reasons.append(f"ML and RAG disagree: {checker.agreement_reason}")
    if policy.requires_human_approval:
        approval_docs = ", ".join(
            m.doc_id for m in policy.matches if m.severity == "human_approval"
        )
        reasons.append(f"Policy requires human approval ({approval_docs})")

    if ml.prediction == "NO_GO" or policy.hard_block:
        return "recommend_block", reasons
    if not checker.ml_trusted or not checker.rag_trusted:
        return "recommend_caution", reasons
    if checker.agree is False or policy.requires_human_approval:
        return "recommend_caution", reasons

    if not reasons:
        reasons.append("ML predicted GO, trust checks passed, and no blocking or approval policy matched")
    return "recommend_deploy", reasons


_SUMMARY_ID_TOKENS = re.compile(
    r"\b(?:UPC|DEP|SITE|DEV|TRK|DEC|SYNTH)_[A-Za-z0-9_-]+\b", re.IGNORECASE
)


def _summary_withhold_reasons(text: str, deployment_id: str | None = None) -> list[str]:
    reasons: list[str] = []
    if not text.strip():
        reasons.append("empty summary")
    cleaned = _SUMMARY_ID_TOKENS.sub("", text)
    if deployment_id:
        cleaned = re.sub(re.escape(deployment_id), "", cleaned, flags=re.IGNORECASE)
    if _number_tokens(cleaned) or EVIDENCE_LABEL.search(text):
        reasons.append("used standalone numbers outside document citations")
    if POLICY_LANGUAGE.search(text):
        reasons.append("used policy or obligation language outside verbatim policy quotes")
    return reasons


def _build_summary(
    ml: MLAssessment,
    policy: PolicyAssessment,
    rag: RAGAssessment,
    checker: CheckerAssessment,
    verdict: Verdict,
    verdict_reasons: list[str],
    generator: Generator | None,
) -> tuple[str | None, str | None, str | None]:
    if generator is None:
        return None, None, None

    # Omit verbatim policy rules from the summarizer prompt (they are rendered
    # verbatim in their own card); prompting with "Policy" nudges models to
    # echo the word "policy", which triggers POLICY_LANGUAGE withholding.
    prompt = (
        f"FINAL ADVISORY VERDICT (already decided): {verdict}\n"
        f"ML PREDICTION: {ml.prediction} ({ml.risk_band} band) for {ml.vendor_name} {ml.device_type}\n"
        f"ACTIVE RISK FLAGS: {', '.join(ml.active_flags) or 'none'}\n"
        f"ML TRUSTED: {checker.ml_trusted} ({'; '.join(checker.ml_trust_reasons) or 'ok'})\n\n"
        f"RAG EVIDENCE VERDICT: {rag.verdict}\n"
        f"RAG TRUSTED: {checker.rag_trusted} ({'; '.join(checker.rag_trust_reasons) or 'ok'})\n"
        f"EXTERNAL PROVENANCE: {rag.has_external_provenance}\n"
        f"RAG EXPLANATION: {rag.explanation or rag.withheld or '(none)'}\n\n"
        f"CHECKER AGREEMENT: {checker.agree} ({checker.agreement_reason})"
    )
    result = generate_structured(
        generator,
        ORCHESTRATOR_SUMMARY_PROMPT,
        prompt,
        required_fields={"summary": str},
        validator=lambda d: [] if d["summary"].strip() else ["summary must be non-empty"],
        max_retries=1,
    )
    if result.data is None:
        return None, None, result.error
    text = result.data["summary"].strip()
    violations = _summary_withhold_reasons(text, deployment_id=ml.deployment_id)
    if violations:
        return None, None, "; ".join(violations)
    return text, generator.name, None


def run_orchestrator(
    deployment_id: str,
    upcoming_df: pd.DataFrame,
    scores_df: pd.DataFrame,
    records: list[dict],
    backend: SearchBackend,
    generator: Generator | None = None,
    threshold: float | None = None,
    gate_config: GateConfig = DEFAULT_GATE,
    enable_refinement: bool = True,
    index_version: str | None = None,
) -> OrchestratorResult:
    """Run ML -> Policy -> RAG -> Checker -> deterministic verdict with step traces."""
    run_id = f"run-{uuid.uuid4().hex[:12]}"
    traces: list[StepTrace] = []

    t0 = time.perf_counter()
    ml, enriched_row = run_ml_specialist(deployment_id, upcoming_df, scores_df, threshold=threshold)
    traces.append(
        StepTrace(
            step="ml_specialist",
            status="ok",
            latency_ms=int((time.perf_counter() - t0) * 1000),
            detail={"prediction": ml.prediction, "unseen": ml.unseen_categories},
        )
    )

    guard_ml_ready(ml)

    t1 = time.perf_counter()
    policy = run_policy_specialist(ml, records, backend)
    traces.append(
        StepTrace(
            step="policy_specialist",
            status="ok",
            latency_ms=int((time.perf_counter() - t1) * 1000),
            detail={
                "matched": len(policy.matches),
                "hard_block": policy.hard_block,
                "human_approval": policy.requires_human_approval,
            },
        )
    )

    t2 = time.perf_counter()
    rag = run_rag_specialist(
        ml,
        enriched_row,
        records,
        backend,
        generator=generator,
        gate_config=gate_config,
        enable_refinement=enable_refinement,
    )
    traces.append(
        StepTrace(
            step="rag_specialist",
            status="ok" if rag.error is None else "error",
            latency_ms=int((time.perf_counter() - t2) * 1000),
            detail={
                "verdict": rag.verdict,
                "refinement_hops": rag.refinement_hops,
                "matched_chunks": rag.matched_chunks,
                "withheld": rag.withheld,
            },
        )
    )

    guard_checker_ready(ml, policy, rag)

    t3 = time.perf_counter()
    checker = run_checker(ml, rag, generator=generator, gate_config=gate_config)
    traces.append(
        StepTrace(
            step="checker",
            status="ok",
            latency_ms=int((time.perf_counter() - t3) * 1000),
            detail={
                "ml_trusted": checker.ml_trusted,
                "rag_trusted": checker.rag_trusted,
                "agree": checker.agree,
            },
        )
    )

    t4 = time.perf_counter()
    verdict, verdict_reasons = decide_verdict(ml, policy, checker)
    traces.append(
        StepTrace(
            step="decide_verdict",
            status="ok",
            latency_ms=int((time.perf_counter() - t4) * 1000),
            detail={"verdict": verdict},
        )
    )

    t5 = time.perf_counter()
    summary, summary_by, summary_withheld = _build_summary(
        ml, policy, rag, checker, verdict, verdict_reasons, generator
    )
    traces.append(
        StepTrace(
            step="summary",
            status="withheld" if summary_withheld else ("ok" if summary else "skipped"),
            latency_ms=int((time.perf_counter() - t5) * 1000),
            detail={"generated_by": summary_by, "withheld": summary_withheld},
        )
    )

    return OrchestratorResult(
        run_id=run_id,
        deployment_id=deployment_id,
        prompt_version=PROMPT_VERSION,
        index_version=index_version,
        verdict=verdict,
        verdict_reasons=verdict_reasons,
        ml=ml,
        policy=policy,
        rag=rag,
        checker=checker,
        summary=summary,
        summary_generated_by=summary_by,
        summary_withheld=summary_withheld,
        traces=traces,
    )
