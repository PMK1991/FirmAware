"""LangGraph cyclic Decision Briefing Agent (`prioritize -> draft <-> critique`).

This is the one genuinely cyclic workflow in FirmAware (S18/S19 lesson):
  prioritize -> draft -> det_check -> critique -> (revise -> draft) | END

`langgraph` is imported lazily inside `build_briefing_graph()` so the rest of
`firmaware` (and the public `app` / AML `train` images) never require it.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, TypedDict

from ...rag.generate import Generator
from ..contracts import (
    BriefingDraft,
    BriefingRunResult,
    OrchestratorResult,
    PrioritizedEvidence,
    RecipientBriefingResult,
    RecipientRole,
)
from ..store import WorkflowStore
from .critique import critique_briefing, deterministic_briefing_checks
from .dispatch import (
    EmailBackend,
    GuardrailConfig,
    SimulatedEmailSink,
    check_guardrails,
    guardrail_config_from_env,
)
from .drafter import draft_briefing
from .prioritizer import prioritize_evidence


class BriefingState(TypedDict, total=False):
    orchestrator_result: OrchestratorResult
    role: RecipientRole
    max_revisions: int
    prioritized: PrioritizedEvidence
    draft: BriefingDraft
    det_violations: list[str]
    critique_passed: bool
    critique_feedback: str | None
    last_critique_reason: str | None
    revision_count: int
    history: list[dict[str, Any]]
    outcome: str


def build_briefing_graph(
    writer_generator: Generator,
    critic_generator: Generator | None = None,
):
    """Compile the 5-node cyclic LangGraph StateGraph for one stakeholder briefing."""
    from langgraph.graph import END, StateGraph

    critic = critic_generator or writer_generator

    def prioritize_node(state: BriefingState) -> dict[str, Any]:
        prioritized = prioritize_evidence(
            state["orchestrator_result"], state["role"], writer_generator
        )
        return {"prioritized": prioritized}

    def draft_node(state: BriefingState) -> dict[str, Any]:
        draft = draft_briefing(
            state["prioritized"],
            state["orchestrator_result"],
            state["role"],
            writer_generator,
            critique_feedback=state.get("critique_feedback"),
        )
        return {"draft": draft}

    def det_check_node(state: BriefingState) -> dict[str, Any]:
        violations = deterministic_briefing_checks(
            state["draft"], state["orchestrator_result"]
        )
        if not violations:
            return {"det_violations": []}
        reason = "Deterministic check failed: " + "; ".join(violations)
        history = list(state.get("history", []))
        history.append(
            {
                "attempt": state.get("revision_count", 0) + 1,
                "stage": "deterministic",
                "passed": False,
                "reason": reason,
                "subject": state["draft"].subject,
                "body": state["draft"].body,
            }
        )
        return {
            "det_violations": violations,
            "critique_passed": False,
            "last_critique_reason": reason,
            "history": history,
        }

    def route_after_det_check(state: BriefingState) -> str:
        return "revise" if state.get("det_violations") else "critique"

    def critique_node(state: BriefingState) -> dict[str, Any]:
        verdict = critique_briefing(
            state["draft"], state["orchestrator_result"], state["role"], critic
        )
        history = list(state.get("history", []))
        history.append(
            {
                "attempt": state.get("revision_count", 0) + 1,
                "stage": "critic",
                "checked_by": verdict.checked_by,
                "passed": verdict.passed,
                "reason": verdict.reason,
                "subject": state["draft"].subject,
                "body": state["draft"].body,
            }
        )
        if verdict.passed:
            return {
                "critique_passed": True,
                "outcome": "ready_to_send",
                "history": history,
            }
        return {
            "critique_passed": False,
            "last_critique_reason": verdict.reason,
            "history": history,
        }

    def route_after_critique(state: BriefingState) -> str:
        return "done" if state.get("critique_passed") else "revise"

    def revise_node(state: BriefingState) -> dict[str, Any]:
        revisions = state.get("revision_count", 0)
        max_rev = state.get("max_revisions", 2)
        if revisions < max_rev:
            return {
                "revision_count": revisions + 1,
                "critique_feedback": state.get("last_critique_reason"),
            }
        return {"outcome": "manual_review"}

    def route_after_revise(state: BriefingState) -> str:
        return "done" if state.get("outcome") == "manual_review" else "draft"

    builder = StateGraph(BriefingState)
    builder.add_node("prioritize", prioritize_node)
    builder.add_node("draft", draft_node)
    builder.add_node("det_check", det_check_node)
    builder.add_node("critique", critique_node)
    builder.add_node("revise", revise_node)

    builder.set_entry_point("prioritize")
    builder.add_edge("prioritize", "draft")
    builder.add_edge("draft", "det_check")
    builder.add_conditional_edges(
        "det_check", route_after_det_check, {"revise": "revise", "critique": "critique"}
    )
    builder.add_conditional_edges(
        "critique", route_after_critique, {"done": END, "revise": "revise"}
    )
    builder.add_conditional_edges(
        "revise", route_after_revise, {"draft": "draft", "done": END}
    )
    return builder.compile()


def _utc_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def run_briefing_agent(
    orchestrator_result: OrchestratorResult,
    store: WorkflowStore,
    writer_generator: Generator,
    critic_generator: Generator | None = None,
    email_backend: EmailBackend | None = None,
    guardrail_config: GuardrailConfig | None = None,
    max_revisions: int = 2,
) -> BriefingRunResult:
    """Coordinate role-tailored briefings for one `recommend_caution` deployment."""
    deployment_id = orchestrator_result.deployment_id
    run_id = orchestrator_result.run_id

    if orchestrator_result.verdict != "recommend_caution":
        return BriefingRunResult(
            deployment_id=deployment_id,
            run_id=run_id,
            site_id=orchestrator_result.ml.site_id,
            verdict=orchestrator_result.verdict,
            status="skipped",
            reason=(
                f"Verdict is '{orchestrator_result.verdict}'; Decision Briefing Agent "
                "activates only on 'recommend_caution'."
            ),
        )

    store.record_agent_run(orchestrator_result)
    status_label = store.write_deployment_status(
        deployment_id,
        "HUMAN_APPROVAL_NEEDED",
        ml_score=orchestrator_result.ml.probability,
        run_id=run_id,
    )

    site_id = orchestrator_result.ml.site_id
    recipients = store.get_recipients(site_id, approval_type="recommend_caution")
    if not recipients:
        return BriefingRunResult(
            deployment_id=deployment_id,
            run_id=run_id,
            site_id=site_id,
            verdict=orchestrator_result.verdict,
            status="no_recipients",
            status_tracking_label=status_label,
            reason=f"No recipients registered for site {site_id!r} and 'recommend_caution'.",
        )

    backend = email_backend or SimulatedEmailSink()
    config = guardrail_config or guardrail_config_from_env()
    graph = build_briefing_graph(writer_generator, critic_generator=critic_generator)

    recipient_results: list[RecipientBriefingResult] = []
    for recipient in recipients:
        if store.has_approval_request(deployment_id, run_id, recipient.recipient_id):
            recipient_results.append(
                RecipientBriefingResult(
                    recipient_id=recipient.recipient_id,
                    role=recipient.role,
                    email=recipient.email,
                    outcome="duplicate_skipped",
                    request_id=None,
                    tracking_label=None,
                    revision_count=0,
                    dispatch_detail="approval request already recorded for this run",
                )
            )
            continue

        try:
            final_state = graph.invoke(
                {
                    "orchestrator_result": orchestrator_result,
                    "role": recipient.role,
                    "max_revisions": max_revisions,
                    "revision_count": 0,
                    "history": [],
                }
            )
        except Exception as error:  # noqa: BLE001 - isolate per-recipient failures cleanly
            recipient_results.append(
                RecipientBriefingResult(
                    recipient_id=recipient.recipient_id,
                    role=recipient.role,
                    email=recipient.email,
                    outcome="error",
                    request_id=None,
                    tracking_label=None,
                    revision_count=0,
                    last_critique_reason=f"{type(error).__name__}: {error}",
                )
            )
            continue

        outcome = final_state.get("outcome", "manual_review")
        draft: BriefingDraft | None = final_state.get("draft")
        revisions = int(final_state.get("revision_count", 0))
        last_reason = final_state.get("last_critique_reason")
        history = list(final_state.get("history", []))

        if outcome != "ready_to_send" or draft is None:
            req_id, label = store.create_approval_request(
                deployment_id=deployment_id,
                run_id=run_id,
                recipient_id=recipient.recipient_id,
                status="manual_review",
                revision_count=revisions,
                briefing_subject=draft.subject if draft else None,
                briefing_body=draft.body if draft else None,
                briefing_sent_at=None,
                last_critique_reason=last_reason,
            )
            recipient_results.append(
                RecipientBriefingResult(
                    recipient_id=recipient.recipient_id,
                    role=recipient.role,
                    email=recipient.email,
                    outcome="manual_review",
                    request_id=req_id,
                    tracking_label=label,
                    revision_count=revisions,
                    draft=draft,
                    last_critique_reason=last_reason,
                    history=history,
                )
            )
            continue

        violations = check_guardrails(
            recipient=recipient,
            deployment_id=deployment_id,
            run_id=run_id,
            store=store,
            config=config,
            is_external=backend.is_external,
        )
        if violations:
            block_reason = "; ".join(violations)
            req_id, label = store.create_approval_request(
                deployment_id=deployment_id,
                run_id=run_id,
                recipient_id=recipient.recipient_id,
                status="guardrail_blocked",
                revision_count=revisions,
                briefing_subject=draft.subject,
                briefing_body=draft.body,
                briefing_sent_at=None,
                last_critique_reason=block_reason,
            )
            recipient_results.append(
                RecipientBriefingResult(
                    recipient_id=recipient.recipient_id,
                    role=recipient.role,
                    email=recipient.email,
                    outcome="guardrail_blocked",
                    request_id=req_id,
                    tracking_label=label,
                    revision_count=revisions,
                    draft=draft,
                    last_critique_reason=block_reason,
                    history=history,
                )
            )
            continue

        detail = backend.send(
            recipient=recipient,
            draft=draft,
            deployment_id=deployment_id,
            run_id=run_id,
            prompt_version=orchestrator_result.prompt_version,
        )
        sent_at = _utc_iso()
        req_id, label = store.create_approval_request(
            deployment_id=deployment_id,
            run_id=run_id,
            recipient_id=recipient.recipient_id,
            status="waiting",
            revision_count=revisions,
            briefing_subject=draft.subject,
            briefing_body=draft.body,
            briefing_sent_at=sent_at,
            last_critique_reason=last_reason if revisions > 0 else None,
        )
        recipient_results.append(
            RecipientBriefingResult(
                recipient_id=recipient.recipient_id,
                role=recipient.role,
                email=recipient.email,
                outcome="sent",
                request_id=req_id,
                tracking_label=label,
                revision_count=revisions,
                draft=draft,
                last_critique_reason=last_reason if revisions > 0 else None,
                dispatch_detail=detail,
                history=history,
            )
        )

    non_duplicate = [r for r in recipient_results if r.outcome != "duplicate_skipped"]
    if non_duplicate and all(r.outcome == "manual_review" for r in non_duplicate):
        status_label = store.write_deployment_status(
            deployment_id,
            "MANUAL_REVIEW",
            ml_score=orchestrator_result.ml.probability,
            run_id=run_id,
        )

    return BriefingRunResult(
        deployment_id=deployment_id,
        run_id=run_id,
        site_id=site_id,
        verdict=orchestrator_result.verdict,
        status="complete",
        status_tracking_label=status_label,
        recipients=recipient_results,
    )
