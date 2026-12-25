"""Step 1 of Decision Briefing Agent: role-tailored evidence prioritization."""

from __future__ import annotations

from ...rag.generate import Generator
from ..contracts import OrchestratorResult, PrioritizedEvidence, RecipientRole
from ..prompts import BRIEFING_PRIORITIZE_PROMPT, ROLE_GUIDANCE
from ..structured import generate_structured


def _validate_prioritized(data: dict) -> list[str]:
    points = data["ranked_points"]
    if not points or not all(isinstance(item, str) and item.strip() for item in points):
        return ["ranked_points must be a non-empty list of non-empty strings"]
    return []


def case_facts_block(result: OrchestratorResult) -> str:
    """Deterministic verified case summary shared across prioritizer, drafter, and critic."""
    policy_lines = (
        "; ".join(result.policy.reasons) if result.policy.reasons else "none matched"
    )
    unseen_lines = (
        ", ".join(f"{k}={v}" for k, v in sorted(result.ml.unseen_categories.items()))
        or "none"
    )
    return (
        f"DEPLOYMENT FACTS\n"
        f"Deployment ID: {result.deployment_id}\n"
        f"{result.ml.context_block}\n"
        f"Site ID: {result.ml.site_id}\n"
        f"Unseen categories (OOD): {unseen_lines}\n\n"
        f"POLICY SPECIALIST\n"
        f"- Matched policies: {policy_lines}\n\n"
        f"RAG SPECIALIST\n"
        f"- Verdict: {result.rag.verdict}\n"
        f"- Matched chunks: {result.rag.matched_chunks} across {result.rag.distinct_docs} doc(s)\n"
        f"- Gate reasons: {'; '.join(result.rag.reasons) or 'passed'}\n"
        f"- Explanation: {result.rag.explanation or result.rag.withheld or '(none)'}\n\n"
        f"CHECKER\n"
        f"- ML trusted: {result.checker.ml_trusted} ({'; '.join(result.checker.ml_trust_reasons) or 'ok'})\n"
        f"- RAG trusted: {result.checker.rag_trusted} ({'; '.join(result.checker.rag_trust_reasons) or 'ok'})\n"
        f"- Agreement: {result.checker.agree} ({result.checker.agreement_reason})\n"
        f"- Independent external corroboration: {result.checker.independent_corroboration}\n\n"
        f"ORCHESTRATOR VERDICT: {result.verdict}\n"
        f"VERDICT REASONS: {'; '.join(result.verdict_reasons)}"
    )


def prioritize_evidence(
    result: OrchestratorResult,
    role: RecipientRole,
    generator: Generator,
) -> PrioritizedEvidence:
    """Rank verified case facts for `role` and emit an explicit `gap_note` when priority data is absent."""
    guidance = ROLE_GUIDANCE.get(role)
    if guidance is None:
        raise ValueError(f"Unsupported recipient role: {role!r}")

    prompt = (
        f"RECIPIENT ROLE: {role}\n"
        f"ROLE GUIDANCE: {guidance}\n\n"
        f"{case_facts_block(result)}"
    )
    structured = generate_structured(
        generator,
        BRIEFING_PRIORITIZE_PROMPT,
        prompt,
        required_fields={"ranked_points": list, "gap_note": str},
        validator=_validate_prioritized,
        max_retries=1,
    )
    if structured.data is None:
        raise RuntimeError(f"Evidence prioritization failed: {structured.error}")
    return PrioritizedEvidence(
        ranked_points=[p.strip() for p in structured.data["ranked_points"]],
        gap_note=structured.data["gap_note"].strip(),
    )
