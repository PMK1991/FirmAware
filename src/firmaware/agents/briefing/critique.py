"""Step 3 of Decision Briefing Agent: dual-gate deterministic + cross-model critique."""

from __future__ import annotations

import re

from ...rag.generate import CITATION, EVIDENCE_LABEL, NUMBER, POLICY_LANGUAGE, Generator
from ..contracts import (
    BriefingDraft,
    CritiqueVerdict,
    OrchestratorResult,
    RecipientRole,
)
from ..prompts import BRIEFING_CRITIQUE_PROMPT
from ..structured import generate_structured
from .prioritizer import case_facts_block

_IDENTIFIER_TOKENS = re.compile(
    r"\b(?:UPC|DEP|SITE|DEV|TRK|DEC|SYNTH)_[A-Za-z0-9_-]+\b", re.IGNORECASE
)
_BULLET_LINE = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s+", re.MULTILINE)
_OVERCONFIDENT = re.compile(
    r"\b(?:fully verified|confirmed safe|complete historical coverage|high confidence|proven safe)\b",
    re.IGNORECASE,
)


def _briefing_number_tokens(text: str, extra_ids: tuple[str, ...] = ()) -> set[str]:
    stripped = _IDENTIFIER_TOKENS.sub("", text)
    for ident in extra_ids:
        if ident:
            stripped = re.sub(re.escape(ident), "", stripped, flags=re.IGNORECASE)
    stripped = EVIDENCE_LABEL.sub("", CITATION.sub("", stripped))
    return set(NUMBER.findall(stripped.replace(",", "")))


def _sentence_count(body: str) -> int:
    # Split on sentence-ending punctuation not followed by a digit (avoids 0.3759 / 4.1.0).
    cleaned = body.strip()
    if not cleaned:
        return 0
    parts = [s.strip() for s in re.split(r"(?<=[.!?])(?!\d)\s+", cleaned) if s.strip()]
    return len(parts)


def deterministic_briefing_checks(
    draft: BriefingDraft,
    result: OrchestratorResult,
) -> list[str]:
    """Free, 0-ms mechanical gate run before spending a cross-model critic call."""
    violations: list[str] = []
    body = draft.body.strip()
    subject = draft.subject.strip()

    if not subject:
        violations.append("subject is empty")
    if not body:
        violations.append("body is empty")
        return violations

    if result.deployment_id not in body:
        violations.append(f"body does not name deployment_id '{result.deployment_id}'")
    if result.ml.vendor_name.lower() not in body.lower():
        violations.append(f"body does not name vendor '{result.ml.vendor_name}'")

    if _BULLET_LINE.search(body):
        violations.append("body uses bullet points or numbered list items")

    sentences = _sentence_count(body)
    if sentences < 2 or sentences > 5:
        violations.append(f"body has {sentences} sentence(s); expected 3 to 4 sentences")

    extra_ids = (result.deployment_id, result.ml.site_id)
    allowed_numbers = _briefing_number_tokens(case_facts_block(result), extra_ids=extra_ids)
    stray = sorted(_briefing_number_tokens(body, extra_ids=extra_ids) - allowed_numbers)
    if stray:
        violations.append(f"body contains ungrounded number(s): {', '.join(stray)}")

    if POLICY_LANGUAGE.search(body):
        violations.append("body uses policy or obligation language outside verbatim policy quotes")

    if (not result.checker.ml_trusted or not result.checker.rag_trusted) and _OVERCONFIDENT.search(
        body
    ):
        violations.append("body overstates confidence despite untrusted ML or RAG signals")

    return violations


def _validate_critique(data: dict) -> list[str]:
    if not data["passed"] and not data["reason"].strip():
        return ["reason must be non-empty when passed is false"]
    return []


def critique_briefing(
    draft: BriefingDraft,
    result: OrchestratorResult,
    role: RecipientRole,
    critic_generator: Generator,
) -> CritiqueVerdict:
    """Cross-model 4-rule semantic audit; fails closed on invalid structured replies."""
    prompt = (
        f"STAKEHOLDER ROLE: {role}\n\n"
        f"DRAFT SUBJECT: {draft.subject}\n"
        f"DRAFT BODY: {draft.body}\n\n"
        f"VERIFIED CASE DATA:\n{case_facts_block(result)}"
    )
    structured = generate_structured(
        critic_generator,
        BRIEFING_CRITIQUE_PROMPT,
        prompt,
        required_fields={"passed": bool, "reason": str},
        validator=_validate_critique,
        max_retries=1,
    )
    if structured.data is None:
        return CritiqueVerdict(
            passed=False,
            reason=f"Critic failed closed: {structured.error}",
            checked_by=critic_generator.name,
        )
    return CritiqueVerdict(
        passed=bool(structured.data["passed"]),
        reason=structured.data["reason"].strip(),
        checked_by=critic_generator.name,
    )
