"""Decision Briefing Agent: role-tailored Evaluator-Optimizer workflow."""

from .critique import critique_briefing, deterministic_briefing_checks
from .dispatch import (
    EmailBackend,
    GuardrailConfig,
    SimulatedEmailSink,
    check_guardrails,
    guardrail_config_from_env,
)
from .drafter import draft_briefing
from .graph import build_briefing_graph, run_briefing_agent
from .prioritizer import prioritize_evidence

__all__ = [
    "EmailBackend",
    "GuardrailConfig",
    "SimulatedEmailSink",
    "build_briefing_graph",
    "check_guardrails",
    "critique_briefing",
    "deterministic_briefing_checks",
    "draft_briefing",
    "guardrail_config_from_env",
    "prioritize_evidence",
    "run_briefing_agent",
]
