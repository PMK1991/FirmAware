"""Policy Specialist: deterministic governance matching over verbatim policy chunks.

FirmGuard designed a Policy Specialist and parked it; FirmAware already
retrieves exact-scope Policy chunks with their Exception Process attached.
Keeping this specialist 100% deterministic guarantees that policy rules are
never paraphrased, dropped, or softened by an LLM.
"""

from __future__ import annotations

import re

from ...rag.flags import mentions
from ...rag.retrieval import ROUTE_LIMITS, SearchBackend
from ..contracts import MLAssessment, PolicyAssessment, PolicyRuleMatch, PolicySeverity

# Split off the trailing Exception Process before classifying rule severity:
# every rule chunk carries its policy's Exception Process (which mentions
# "approval" and "signed authorization" for deviations), so scanning the whole
# chunk would misclassify informational rules as mandatory approvals.
_EXCEPTION_SPLIT = re.compile(r"\n?#{1,3}\s*Exception Process\b|\bException Process\b", re.IGNORECASE)

_HARD_BLOCK = re.compile(
    r"\bprohibited\b(?!\s+unless)"
    r"|\bforbidden\b"
    r"|\bmust not\b"
    r"|\bblocked\b"
    r"|\bno\b[^.\n]{0,40}\bmay be deployed\b",
    re.IGNORECASE,
)

_HUMAN_APPROVAL = re.compile(
    r"\bprohibited\s+unless\b"
    r"|\b(?:peer|engineering|formal)\s+(?:review|assessment)\b"
    r"|\b(?:approv(?:al|ed)|sign[- ]?off|authoriz(?:ation|ed)|verified by)\b"
    r"|\b(?:requires?|needs?)\b[^.\n]{0,60}\b(?:review|approval|presence|engineer|override|sign[- ]?off)\b",
    re.IGNORECASE,
)


def classify_policy_rule(chunk_text: str) -> PolicySeverity:
    """Classify a policy chunk's operative rule text without being misled by its Exception Process."""
    rule_body = _EXCEPTION_SPLIT.split(chunk_text, maxsplit=1)[0]
    if _HARD_BLOCK.search(rule_body):
        return "hard_block"
    if _HUMAN_APPROVAL.search(rule_body):
        return "human_approval"
    return "advisory"


def run_policy_specialist(
    ml: MLAssessment,
    records: list[dict],
    backend: SearchBackend,
    limit: int = ROUTE_LIMITS["policy"],
) -> PolicyAssessment:
    """Match policies by exact `site_criticality_scope` and active-flag keywords (vectorless)."""
    scoped_records = [
        record
        for record in records
        if record.get("document_type") == "Policy"
        and record.get("site_criticality_scope") == ml.site_criticality
    ]
    scope_by_doc = {record["doc_id"]: record.get("site_criticality_scope") for record in scoped_records}

    candidates = [
        chunk
        for doc_id in sorted(scope_by_doc)
        for chunk in backend.chunks_of(doc_id)
        if chunk.get("chunk_kind") in {"rule", "whole"}
    ]

    scored = [
        ([flag for flag in ml.active_flags if mentions(chunk["text"], flag)], chunk)
        for chunk in candidates
    ]
    # Rule chunks first, matching `rag/retrieval.py`: collapsed whole-PDF
    # policies mention every flag and would otherwise crowd out individual rules.
    ranked = sorted(
        ((matched_flags, chunk) for matched_flags, chunk in scored if matched_flags),
        key=lambda pair: (pair[1].get("chunk_kind") != "rule", -len(pair[0]), pair[1]["chunk_id"]),
    )

    matches: list[PolicyRuleMatch] = []
    for matched_flags, chunk in ranked[:limit]:
        severity = classify_policy_rule(chunk["text"])
        matches.append(
            PolicyRuleMatch(
                doc_id=chunk["doc_id"],
                chunk_id=chunk["chunk_id"],
                site_criticality_scope=scope_by_doc.get(chunk["doc_id"]),
                matched_flags=matched_flags,
                verbatim_text=chunk["text"],
                severity=severity,
            )
        )

    hard_block = any(match.severity == "hard_block" for match in matches)
    requires_human_approval = any(match.severity == "human_approval" for match in matches)

    reasons: list[str] = []
    for match in matches:
        flags_joined = ", ".join(match.matched_flags)
        reasons.append(f"{match.doc_id} ({match.severity}) matched [{flags_joined}]")

    return PolicyAssessment(
        deployment_id=ml.deployment_id,
        site_criticality=ml.site_criticality,
        matches=matches,
        hard_block=hard_block,
        requires_human_approval=requires_human_approval,
        reasons=reasons,
    )
