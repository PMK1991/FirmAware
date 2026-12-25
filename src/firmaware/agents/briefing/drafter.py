"""Step 2 of Decision Briefing Agent: role-tailored briefing drafter."""

from __future__ import annotations

from ...rag.generate import Generator
from ..contracts import (
    BriefingDraft,
    OrchestratorResult,
    PrioritizedEvidence,
    RecipientRole,
)
from ..prompts import BRIEFING_DRAFT_PROMPT
from ..structured import generate_structured

_ROLE_LABELS = {
    "security_lead": "OT Security Lead (focused on technical risk, CVEs, protocol flags, and trust checks)",
    "site_manager": "Site Operations Manager (focused on maintenance window, scheduling, downtime, and trust checks)",
}


def _validate_draft(data: dict) -> list[str]:
    errors: list[str] = []
    if not data["subject"].strip():
        errors.append("subject must be non-empty")
    if not data["body"].strip():
        errors.append("body must be non-empty")
    return errors


def draft_briefing(
    prioritized: PrioritizedEvidence,
    result: OrchestratorResult,
    role: RecipientRole,
    generator: Generator,
    critique_feedback: str | None = None,
) -> BriefingDraft:
    """Write a concise role-tailored briefing subject and body from prioritized facts."""
    role_desc = _ROLE_LABELS.get(role, role)
    points_text = "\n".join(f"- {point}" for point in prioritized.ranked_points)
    prompt = (
        f"RECIPIENT: {role_desc}\n"
        f"DEPLOYMENT: {result.deployment_id} ({result.ml.vendor_name} {result.ml.device_type}, "
        f"site {result.ml.site_id})\n"
        f"ORCHESTRATOR VERDICT: {result.verdict}\n\n"
        f"DEPLOYMENT FACTS (only numbers shown here may appear in the draft):\n"
        f"{result.ml.context_block}\n\n"
        f"PRIORITIZED CASE EVIDENCE (most to least relevant for {role}):\n"
        f"{points_text}\n\n"
        f"MISSING EVIDENCE / GAP NOTE:\n"
        f"{prioritized.gap_note or 'None'}"
    )
    if critique_feedback:
        prompt += (
            "\n\nMANDATORY REWRITE FEEDBACK FROM PRIOR ATTEMPT "
            "(fix every issue named below without introducing new violations):\n"
            f"{critique_feedback}"
        )

    structured = generate_structured(
        generator,
        BRIEFING_DRAFT_PROMPT,
        prompt,
        required_fields={"subject": str, "body": str},
        validator=_validate_draft,
        max_retries=1,
    )
    if structured.data is None:
        raise RuntimeError(f"Briefing drafting failed: {structured.error}")
    return BriefingDraft(
        subject=structured.data["subject"].strip(),
        body=structured.data["body"].strip(),
    )
