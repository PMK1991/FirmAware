"""RAG Specialist: 6-route retrieval, optional 1-hop refinement, gate, and grounded prose.

FirmAware's `rag.retrieval` already solves multi-type document coverage
deterministically via six typed routes, so a multi-hop loop is not needed on
every deployment. One bounded refinement hop runs only when a covered vendor
lands `low_confidence`; out-of-corpus vendors (e.g. Moxa) refuse immediately at
hop 0 with zero LLM calls.
"""

from __future__ import annotations

import re

import pandas as pd

from ...rag.explain import NO_FLAG_INSTRUCTION
from ...rag.gate import DEFAULT_GATE, GateConfig, assess
from ...rag.generate import (
    SYSTEM_PROMPT,
    Generator,
    grounding_checks,
    user_message,
    withhold_reasons,
)
from ...rag.retrieval import (
    EVIDENCE_TYPES,
    ROUTE_LIMITS,
    Hit,
    SearchBackend,
    build_query,
    retrieve,
)
from ..contracts import MLAssessment, RAGAssessment
from ..prompts import RAG_REFINE_PROMPT
from ..structured import generate_structured

_FORBIDDEN_IDS = re.compile(r"\b(?:UPC|DEP)_\d+\b", re.IGNORECASE)


def _validate_refined_query(data: dict) -> list[str]:
    errors: list[str] = []
    query = data["refined_query"].strip()
    reason = data["reason"].strip()
    if not query:
        errors.append("refined_query must be non-empty")
    if _FORBIDDEN_IDS.search(query):
        errors.append("refined_query must not contain deployment IDs (UPC_* or DEP_*)")
    if not reason:
        errors.append("reason must be non-empty")
    return errors


def _merge_hits(existing: list[Hit], incoming: list[Hit]) -> list[Hit]:
    best: dict[str, Hit] = {}
    for hit in (*existing, *incoming):
        cid = hit.chunk["chunk_id"]
        if cid not in best or hit.score > best[cid].score:
            best[cid] = hit
    return sorted(best.values(), key=lambda hit: -hit.score)


def _dedupe_writer_hits(routes: dict[str, list[Hit]]) -> list[Hit]:
    """Non-policy hits in route order, mirroring `Explanation.writer_evidence`."""
    seen: set[str] = set()
    hits: list[Hit] = []
    for route, route_hits in routes.items():
        if route == "policy":
            continue
        for hit in route_hits:
            cid = hit.chunk["chunk_id"]
            if cid not in seen:
                seen.add(cid)
                hits.append(hit)
    return hits


def run_rag_specialist(
    ml: MLAssessment,
    enriched_row: pd.Series,
    records: list[dict],
    backend: SearchBackend,
    generator: Generator | None = None,
    gate_config: GateConfig = DEFAULT_GATE,
    enable_refinement: bool = True,
) -> RAGAssessment:
    """Retrieve, optionally refine once on covered-vendor `low_confidence`, gate, and explain."""
    initial_query = build_query(enriched_row, ml.active_flags)
    queries_run = [initial_query]
    routes = retrieve(enriched_row, ml.active_flags, records, backend)
    assessment = assess(routes["evidence"], ml.vendor_name, ml.active_flags, gate_config)
    refinement_hops = 0

    # Out-of-corpus vendors (`insufficient_evidence`) never refine and never
    # touch the generator. Only a covered vendor whose first query came back
    # thin (`low_confidence`) earns one bounded vendor-scoped refinement hop.
    if (
        enable_refinement
        and generator is not None
        and assessment.verdict == "low_confidence"
    ):
        vendor_doc_ids = frozenset(
            record["doc_id"]
            for record in records
            if record["document_type"] in EVIDENCE_TYPES
            and ml.vendor_name in record["vendors"]
        )
        if vendor_doc_ids:
            missing_flags = [f for f in ml.active_flags if f not in assessment.grounded]
            refine_prompt = (
                f"DEPLOYMENT FACTS\n{ml.context_block}\n\n"
                f"INITIAL QUERY\n{initial_query}\n\n"
                f"GATE FAILURE REASONS\n" + "; ".join(assessment.reasons) + "\n\n"
                f"UNGROUNDED ACTIVE FLAGS\n{', '.join(missing_flags) or 'none'}"
            )
            refined = generate_structured(
                generator,
                RAG_REFINE_PROMPT,
                refine_prompt,
                required_fields={"refined_query": str, "reason": str},
                validator=_validate_refined_query,
                max_retries=1,
            )
            if refined.data is not None:
                followup_query = refined.data["refined_query"].strip()
                queries_run.append(followup_query)
                refinement_hops = 1
                extra = [
                    Hit(chunk, score, "evidence")
                    for chunk, score in backend.search(
                        followup_query, vendor_doc_ids, ROUTE_LIMITS["evidence"]
                    )
                ]
                routes = {**routes, "evidence": _merge_hits(routes["evidence"], extra)}
                assessment = assess(
                    routes["evidence"], ml.vendor_name, ml.active_flags, gate_config
                )

    evidence_hits = list(routes["evidence"])
    has_external = any(
        hit.chunk.get("provenance") == "external_sourced" for hit in evidence_hits
    )

    explanation: str | None = None
    generated_by: str | None = None
    withheld: str | None = None
    error: str | None = None
    checks: dict = {}

    if assessment.verdict == "insufficient_evidence":
        explanation = (
            f"No {ml.vendor_name} evidence exists in the corpus. Documents about other "
            "vendors do not apply, and similarity is not relevance. Refer this deployment "
            "to an engineer familiar with the vendor."
        )
    elif assessment.verdict == "low_confidence":
        explanation = "Low confidence, not explained: " + "; ".join(assessment.reasons)
    elif generator is not None:
        writer_hits = _dedupe_writer_hits(routes)
        message = user_message(ml.context_block, writer_hits)
        if assessment.verdict == "no_flag_evidence":
            message += NO_FLAG_INSTRUCTION
        generation = generator.generate(SYSTEM_PROMPT, message)
        if generation.text is None:
            error = f"{generator.name}: {generation.stop_reason}"
        else:
            checks = grounding_checks(
                generation.text,
                writer_hits,
                ml.context_block,
                ml.active_flags,
                require_citation=assessment.verdict != "no_flag_evidence",
            )
            reasons = withhold_reasons(generation.text, checks)
            if reasons:
                withheld = "; ".join(reasons)
            else:
                generated_by = generator.name
                explanation = generation.text

    return RAGAssessment(
        deployment_id=ml.deployment_id,
        verdict=assessment.verdict,
        reasons=list(assessment.reasons),
        matched_chunks=assessment.matched,
        distinct_docs=assessment.documents,
        mean_score=assessment.mean_score,
        grounded_flags=list(assessment.grounded),
        queries_run=queries_run,
        refinement_hops=refinement_hops,
        evidence_hits=evidence_hits,
        all_routes=routes,
        explanation=explanation,
        generated_by=generated_by,
        withheld=withheld,
        error=error,
        grounding_checks=checks,
        has_external_provenance=has_external,
    )
