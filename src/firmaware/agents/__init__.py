"""Bounded agentic workflow layer above FirmAware's ML and RAG layers."""

from .briefing import (
    EmailBackend,
    GuardrailConfig,
    SimulatedEmailSink,
    build_briefing_graph,
    check_guardrails,
    run_briefing_agent,
)
from .checker import run_checker
from .contracts import (
    ActuationBlockedError,
    BriefingDraft,
    BriefingRunResult,
    CheckerAssessment,
    CritiqueVerdict,
    MLAssessment,
    OrchestratorError,
    OrchestratorResult,
    PolicyAssessment,
    PolicyRuleMatch,
    PrioritizedEvidence,
    RAGAssessment,
    Recipient,
    RecipientBriefingResult,
    StepTrace,
    StructuredResult,
)
from .orchestrator import decide_verdict, run_orchestrator
from .store import SQLiteStore, WorkflowStore, store_from_uri

__all__ = [
    "ActuationBlockedError",
    "BriefingDraft",
    "BriefingRunResult",
    "CheckerAssessment",
    "CritiqueVerdict",
    "EmailBackend",
    "GuardrailConfig",
    "MLAssessment",
    "OrchestratorError",
    "OrchestratorResult",
    "PolicyAssessment",
    "PolicyRuleMatch",
    "PrioritizedEvidence",
    "RAGAssessment",
    "Recipient",
    "RecipientBriefingResult",
    "SQLiteStore",
    "SimulatedEmailSink",
    "StepTrace",
    "StructuredResult",
    "WorkflowStore",
    "build_briefing_graph",
    "check_guardrails",
    "decide_verdict",
    "run_briefing_agent",
    "run_checker",
    "run_orchestrator",
    "store_from_uri",
]
