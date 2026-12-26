"""ML Specialist: deterministic read of scored output, OOD state, and active flags.

No LLM call lives here. FirmGuard S17 observed that asking an LLM to narrate an
ML score from flags alone caused it to invent "solid test history" whenever the
probability sat lower than the flag count suggested. Rendering facts directly
from the validated deployment row and score contract removes that failure mode.
"""

from __future__ import annotations

import json
from typing import Any

import pandas as pd

from ...rag.explain import context_block
from ...rag.flags import deployment_flags
from ...schema import ContractViolation
from ..contracts import MLAssessment

_VALID_PREDICTIONS = {"GO", "NO_GO"}
_VALID_BANDS = {"LOW", "MEDIUM", "HIGH"}


def _parse_unseen(raw: Any) -> dict[str, str]:
    if raw is None or (isinstance(raw, float) and pd.isna(raw)):
        return {}
    if isinstance(raw, dict):
        return {str(k): str(v) for k, v in raw.items()}
    text = str(raw).strip()
    if not text or text == "{}":
        return {}
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as error:
        raise ContractViolation(f"Invalid unseen_categories JSON: {text!r}") from error
    if not isinstance(parsed, dict):
        raise ContractViolation(f"unseen_categories must decode to an object, got {type(parsed).__name__}")
    return {str(k): str(v) for k, v in parsed.items()}


def run_ml_specialist(
    deployment_id: str,
    upcoming_df: pd.DataFrame,
    scores_df: pd.DataFrame,
    threshold: float | None = None,
) -> tuple[MLAssessment, pd.Series]:
    """Return the typed `MLAssessment` and the enriched `deployment_flags` row.

    Enforces FirmAware's scoring contract via `deployment_flags()` so invalid
    inputs fail closed with `ContractViolation` before any downstream agent runs.
    When `scores_df` holds multiple appended runs, the last matching row wins.
    """
    if "deployment_id" not in scores_df.columns:
        raise ContractViolation("Scores DataFrame is missing required column 'deployment_id'")

    flagged = deployment_flags(upcoming_df, mode="scoring")
    if deployment_id not in flagged.index:
        raise ContractViolation(f"Deployment {deployment_id!r} not found in upcoming deployments")

    matching_scores = scores_df.loc[scores_df["deployment_id"] == deployment_id]
    if matching_scores.empty:
        raise ContractViolation(f"Deployment {deployment_id!r} not found in scored deployments")

    score_row = matching_scores.iloc[-1]
    prediction = str(score_row["risk_prediction"])
    risk_band = str(score_row["risk_band"])
    if prediction not in _VALID_PREDICTIONS:
        raise ContractViolation(f"Invalid risk_prediction {prediction!r} for {deployment_id}")
    if risk_band not in _VALID_BANDS:
        raise ContractViolation(f"Invalid risk_band {risk_band!r} for {deployment_id}")

    probability = float(score_row["risk_probability"])
    unseen = _parse_unseen(score_row.get("unseen_categories"))
    model_run = str(score_row.get("model_run", "unknown"))

    enriched = flagged.loc[deployment_id].copy()
    enriched["risk_probability"] = probability
    enriched["risk_prediction"] = prediction
    enriched["risk_band"] = risk_band

    active_flags = list(enriched["active_flags"])
    assessment = MLAssessment(
        deployment_id=deployment_id,
        site_id=str(enriched["site_id"]),
        vendor_name=str(enriched["vendor_name"]),
        device_type=str(enriched["device_type"]),
        site_criticality=str(enriched["site_criticality"]),
        prediction=prediction,  # type: ignore[arg-type]
        risk_band=risk_band,  # type: ignore[arg-type]
        probability=probability,
        threshold=float(threshold) if threshold is not None else None,
        model_run=model_run,
        unseen_categories=unseen,
        active_flags=active_flags,
        context_block=context_block(enriched, active_flags),
    )
    return assessment, enriched
