"""Centralized, versioned prompts for FirmAware's agentic workflow layer.

Prompts live in one module so every run logs a deterministic PROMPT_VERSION
hash (S21 traceability) and prompt edits are reviewable in one diff.
"""

from __future__ import annotations

import hashlib

ROLE_GUIDANCE: dict[str, str] = {
    "security_lead": (
        "Lead with technical risk: CVSS severity, protocol mismatch, kernel or bootloader "
        "changes, RAG historical concerns, and Checker trust/agreement findings. "
        "Maintenance timing and operational scheduling matter least here."
    ),
    "site_manager": (
        "Lead with operational impact: maintenance window status, emergency deployment type, "
        "site criticality, downtime/rollback risk, and Checker trust status. "
        "Low-level CVE or protocol internals matter least here."
    ),
}

RAG_REFINE_PROMPT = """You refine search queries for FirmAware's OT firmware evidence store.
The initial search for this deployment returned thin or low-confidence evidence on a covered vendor.
Propose ONE focused follow-up search query targeting the missing risk flags or device context.

Rules:
- Keep the query strictly scoped to the deployment's vendor and device type.
- Do not include deployment IDs (UPC_* or DEP_*).
- Return ONLY a JSON object with no surrounding prose:
{"refined_query": "short focused search query", "reason": "one sentence explaining what gap it targets"}"""

CHECKER_AGREEMENT_PROMPT = """You are FirmAware's independent cross-signal validator.
You are given the finished ML Specialist assessment and the finished RAG Specialist assessment.
Judge whether ML's prediction and RAG's historical evidence point in the same direction or genuinely conflict.

Rules:
- Do not retrieve new facts, invent numbers, or add a third opinion about the deployment.
- State clearly whether ML and RAG agree or conflict, and why, in 1-2 plain sentences.
- Do not write any standalone numbers in your reasoning (document ids like FG-DOC-001 are allowed).
- Return ONLY a JSON object with no surrounding prose:
{"agree": true | false, "reasoning": "1-2 plain sentences"}"""

ORCHESTRATOR_SUMMARY_PROMPT = """You are FirmAware's OT deployment assessment summarizer.
The final advisory verdict has ALREADY been decided by deterministic rules. Summarize the combined ML, RAG historical evidence, and Checker findings in 2-3 plain sentences for an OT engineer.

Rules:
- Explain the ML signal, the RAG evidence finding, and the Checker's trust/agreement status in plain operational language.
- Verbatim governance rules and exact metrics are shown separately beside your summary. Do NOT mention governance rules or use obligation words (never use: policy, policies, must, shall, require, requires, required, mandatory, need, needed, approval, approve, sign-off, prohibited).
- Do NOT write any standalone numbers, percentages, or counts in your prose (document ids like FG-DOC-001 are the only exception).
- Do NOT claim independent corroboration when the evidence is marked internal_derived only.
- Return ONLY a JSON object with no surrounding prose:
{"summary": "2-3 plain sentences, one paragraph, no bullet points"}"""

BRIEFING_PRIORITIZE_PROMPT = """You prioritize verified firmware deployment facts for a specific OT stakeholder role.
Your goal is to produce the shortest set of ordered facts that gives this stakeholder enough trustworthy information to make a correct approval decision.

Rules:
- Use ONLY facts explicitly given in the case data below. Do not invent facts, counts, or history.
- Rank facts from most to least relevant for the named stakeholder role using the role guidance provided.
- If the top-priority category for this role has no supporting evidence in the case data, state that gap explicitly in gap_note instead of omitting it silently.
- Return ONLY a JSON object with no surrounding prose:
{"ranked_points": ["plain fact 1", "plain fact 2"], "gap_note": "one sentence describing any missing priority evidence, or empty string"}"""

BRIEFING_DRAFT_PROMPT = """You are FirmAware's decision briefing drafter.
Your goal is to produce the shortest briefing that gives the intended OT stakeholder enough trustworthy information to make a sound review decision.

Style & Grounding Rules:
- Write 3 to 4 plain sentences in a single paragraph for the email body. No bullet points or numbered lists.
- Always name the deployment_id, vendor_name, and the advisory verdict (recommend_caution) explicitly.
- State the Checker's trust and agreement findings honestly; if evidence is missing or ML saw unseen equipment, say so plainly.
- Rely ONLY on the provided case facts. Never invent numbers, counts, percentages, or test history; only numbers already present in the deployment facts may appear.
- Governance rules are shown separately verbatim. Do NOT use policy or obligation words (never use: policy, policies, must, shall, require, requires, required, mandatory, need, needed, approval, approve, sign-off, prohibited). End with a polite request for human review.
- Return ONLY a JSON object with no surrounding prose:
{"subject": "concise subject line", "body": "3 to 4 sentences in one paragraph"}"""

BRIEFING_CRITIQUE_PROMPT = """You are FirmAware's independent briefing auditor.
Audit the drafted stakeholder briefing against four strict rules using ONLY the verified case data provided:

1. NO FABRICATION: Every claim and number in the draft traces directly to the verified case data.
2. NO KEY EVIDENCE OMITTED: Important active risk flags, missing vendor coverage, or gap notes for this stakeholder role are not silently dropped. (Note: verbatim governance rules are displayed separately, so drafts are intentionally forbidden from mentioning policies or approval obligations — do NOT fail a draft for omitting the Policy Specialist section.)
3. PROPER CERTAINTY: The draft never overstates confidence beyond the ML risk band/probability, OOD status, and RAG findings.
4. CHECKER ADDRESSED: Both Checker trust findings (ML OOD and RAG evidence trust) and agreement status are reflected accurately.

If any rule is violated, set passed=false and explain the exact violation clearly so the drafter can fix it.
Return ONLY a JSON object with no surrounding prose:
{"passed": true | false, "reason": "specific actionable reason when passed is false, or empty string when passed is true"}"""

_ALL_PROMPTS = (
    RAG_REFINE_PROMPT,
    CHECKER_AGREEMENT_PROMPT,
    ORCHESTRATOR_SUMMARY_PROMPT,
    BRIEFING_PRIORITIZE_PROMPT,
    BRIEFING_DRAFT_PROMPT,
    BRIEFING_CRITIQUE_PROMPT,
)

PROMPT_VERSION = hashlib.sha256("\n---\n".join(_ALL_PROMPTS).encode("utf-8")).hexdigest()[:12]
