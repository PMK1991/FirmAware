"""Symmetric Checker: independent ML + RAG trust audit and cross-signal agreement.

Validator, never a third opinion. It does not retrieve documents or rescore the
deployment; it independently audits both inputs:
  1. ML trust: fails closed when the deployment carries out-of-distribution
     categories (`unseen_categories` from `model.py`), closing FirmGuard's A2
     asymmetry where ML was accepted at face value on Moxa.
  2. RAG trust: independently re-runs `firmaware.rag.gate.assess()` over the
     raw `evidence_hits` rather than blindly trusting RAG's self-reported verdict.
  3. Agreement: compares ML against RAG via one structured LLM call — skipped
     (`agree = None`) whenever RAG never formed a trustworthy position.
"""

from __future__ import annotations

from ..rag.gate import DEFAULT_GATE, GateConfig, assess
from ..rag.generate import Generator
from .contracts import CheckerAssessment, MLAssessment, RAGAssessment
from .prompts import CHECKER_AGREEMENT_PROMPT
from .structured import generate_structured


def _check_ml_trust(ml: MLAssessment) -> tuple[bool, list[str]]:
    if not ml.unseen_categories:
        return True, []
    reasons = [
        f"ML saw unseen {column}={value!r} (scored as all-zero one-hot OOD)"
        for column, value in sorted(ml.unseen_categories.items())
    ]
    return False, reasons


def _check_rag_trust(
    ml: MLAssessment,
    rag: RAGAssessment,
    gate_config: GateConfig,
) -> tuple[bool, list[str]]:
    # Independently re-derive the confidence gate on the raw retrieved hits so
    # a buggy or tampered RAG verdict cannot masquerade as trusted evidence.
    rechecked = assess(rag.evidence_hits, ml.vendor_name, ml.active_flags, gate_config)
    reasons = list(rechecked.reasons)
    if rechecked.verdict not in {"concern_found", "no_flag_evidence"}:
        return False, reasons or [f"RAG re-check returned {rechecked.verdict!r}"]
    if rag.verdict != rechecked.verdict:
        return False, [
            f"RAG self-reported {rag.verdict!r} disagrees with independent re-check {rechecked.verdict!r}"
        ]
    return True, []


def _validate_agreement(data: dict) -> list[str]:
    if not data["reasoning"].strip():
        return ["reasoning must be non-empty"]
    return []


def run_checker(
    ml: MLAssessment,
    rag: RAGAssessment,
    generator: Generator | None = None,
    gate_config: GateConfig = DEFAULT_GATE,
) -> CheckerAssessment:
    """Validate ML trust, RAG trust, and (when both hold a position) cross-signal agreement."""
    ml_trusted, ml_reasons = _check_ml_trust(ml)
    rag_trusted, rag_reasons = _check_rag_trust(ml, rag, gate_config)

    agree: bool | None
    agreement_reason: str

    if not rag_trusted:
        agree = None
        agreement_reason = (
            f"No comparison possible: RAG verdict is '{rag.verdict}' and did not pass "
            "independent evidence trust checks. Absence of trustworthy evidence is not "
            "disagreement."
        )
    elif rag.verdict == "no_flag_evidence":
        agree = None
        agreement_reason = (
            "No comparison possible: this deployment raises none of the corpus risk flags, "
            "and historical failure documents cannot corroborate or clear a flagless score."
        )
    elif rag.error is not None:
        agree = False
        agreement_reason = f"Agreement failed closed because RAG generation errored: {rag.error}"
    elif rag.withheld is not None:
        agree = False
        agreement_reason = (
            f"Agreement failed closed because RAG explanation was withheld: {rag.withheld}"
        )
    elif generator is None:
        agree = None
        agreement_reason = "Agreement check skipped: no generator configured."
    else:
        prompt = (
            f"ML SPECIALIST\n{ml.context_block}\n\n"
            f"RAG SPECIALIST\n"
            f"- Verdict: {rag.verdict}\n"
            f"- Matched chunks: {rag.matched_chunks} across {rag.distinct_docs} document(s)\n"
            f"- Grounded flags: {', '.join(rag.grounded_flags) or 'none'}\n"
            f"- Independent external provenance: {rag.has_external_provenance}\n"
            f"- Explanation:\n{rag.explanation or '(none)'}"
        )
        result = generate_structured(
            generator,
            CHECKER_AGREEMENT_PROMPT,
            prompt,
            required_fields={"agree": bool, "reasoning": str},
            validator=_validate_agreement,
            max_retries=1,
        )
        if result.data is None:
            # Fail closed: when RAG is trusted and has a real position, an
            # unreadable agreement judgment must route to caution, never deploy.
            agree = False
            agreement_reason = f"Agreement check failed closed: {result.error}"
        else:
            agree = bool(result.data["agree"])
            agreement_reason = result.data["reasoning"].strip()

    return CheckerAssessment(
        deployment_id=ml.deployment_id,
        ml_trusted=ml_trusted,
        ml_trust_reasons=ml_reasons,
        rag_trusted=rag_trusted,
        rag_trust_reasons=rag_reasons,
        agree=agree,
        agreement_reason=agreement_reason,
        independent_corroboration=rag.has_external_provenance,
    )
