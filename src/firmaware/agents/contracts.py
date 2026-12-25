"""Typed contracts shared across specialists, Checker, Orchestrator, and Briefing."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Literal

from ..rag.retrieval import Hit

Prediction = Literal["GO", "NO_GO"]
RiskBand = Literal["LOW", "MEDIUM", "HIGH"]
PolicySeverity = Literal["hard_block", "human_approval", "advisory"]
Verdict = Literal["recommend_block", "recommend_caution", "recommend_deploy"]


class OrchestratorError(RuntimeError):
    """Raised when a guard check sees missing or invalid upstream specialist state."""


class ActuationBlockedError(RuntimeError):
    """Raised when an actuation guardrail blocks an outbound workflow action."""


@dataclass(frozen=True)
class StepTrace:
    step: str
    status: str
    latency_ms: int
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class StructuredResult:
    data: dict[str, Any] | None
    error: str | None = None
    raw_text: str | None = None
    attempts: int = 0


@dataclass(frozen=True)
class MLAssessment:
    deployment_id: str
    site_id: str
    vendor_name: str
    device_type: str
    site_criticality: str
    prediction: Prediction
    risk_band: RiskBand
    probability: float
    threshold: float | None
    model_run: str
    unseen_categories: dict[str, str]
    active_flags: list[str]
    context_block: str


@dataclass(frozen=True)
class PolicyRuleMatch:
    doc_id: str
    chunk_id: str
    site_criticality_scope: str | None
    matched_flags: list[str]
    verbatim_text: str
    severity: PolicySeverity


@dataclass(frozen=True)
class PolicyAssessment:
    deployment_id: str
    site_criticality: str
    matches: list[PolicyRuleMatch]
    hard_block: bool
    requires_human_approval: bool
    reasons: list[str]


@dataclass(frozen=True)
class RAGAssessment:
    deployment_id: str
    verdict: str
    reasons: list[str]
    matched_chunks: int
    distinct_docs: int
    mean_score: float | None
    grounded_flags: list[str]
    queries_run: list[str]
    refinement_hops: int
    evidence_hits: list[Hit]
    all_routes: dict[str, list[Hit]]
    explanation: str | None = None
    generated_by: str | None = None
    withheld: str | None = None
    error: str | None = None
    grounding_checks: dict[str, Any] = field(default_factory=dict)
    has_external_provenance: bool = False


@dataclass(frozen=True)
class CheckerAssessment:
    deployment_id: str
    ml_trusted: bool
    ml_trust_reasons: list[str]
    rag_trusted: bool
    rag_trust_reasons: list[str]
    agree: bool | None
    agreement_reason: str
    independent_corroboration: bool


@dataclass(frozen=True)
class OrchestratorResult:
    run_id: str
    deployment_id: str
    prompt_version: str
    index_version: str | None
    verdict: Verdict
    verdict_reasons: list[str]
    ml: MLAssessment
    policy: PolicyAssessment
    rag: RAGAssessment
    checker: CheckerAssessment
    summary: str | None = None
    summary_generated_by: str | None = None
    summary_withheld: str | None = None
    traces: list[StepTrace] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
