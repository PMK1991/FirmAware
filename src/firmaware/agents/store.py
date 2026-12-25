"""Six-table workflow store: local SQLite implementation behind `WorkflowStore`.

Replaces FirmGuard's Oracle Autonomous DB + MongoDB split with one portable,
cloud-agnostic persistence contract. `SQLiteStore` runs locally and in CI with
zero external dependencies; Phase A4 adds a lazy `AzureSQLStore` over Entra ID
Managed Identity using the same logical schema.
"""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

from ..schema import ALLOWED_OUTCOMES
from .contracts import (
    ApprovalStatus,
    DecisionValue,
    DeploymentStatus,
    OrchestratorResult,
    Recipient,
    RecipientRole,
)

DEFAULT_WORKFLOW_DB_URI = "sqlite:///outputs/workflow.db"

VALID_ROLES = frozenset({"security_lead", "site_manager"})
VALID_APPROVAL_TYPES = frozenset({"recommend_caution"})
VALID_APPROVAL_STATUSES = frozenset(
    {"waiting", "manual_review", "guardrail_blocked", "approved", "rejected"}
)
VALID_DECISIONS = frozenset({"approved", "rejected"})
VALID_DEPLOYMENT_STATUSES = frozenset(
    {"GO", "NO_GO", "HUMAN_APPROVAL_NEEDED", "MANUAL_REVIEW", "APPROVED", "REJECTED"}
)

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS notification_recipients (
    recipient_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    tracking_label   TEXT,
    site_id          TEXT NOT NULL,
    approval_type    TEXT NOT NULL CHECK (approval_type IN ('recommend_caution')),
    role             TEXT NOT NULL CHECK (role IN ('security_lead', 'site_manager')),
    email            TEXT NOT NULL,
    created_at       TEXT NOT NULL,
    CONSTRAINT uq_site_type_role UNIQUE (site_id, approval_type, role)
);

CREATE TABLE IF NOT EXISTS agent_runs (
    run_id           TEXT PRIMARY KEY,
    deployment_id    TEXT NOT NULL,
    model_run        TEXT NOT NULL,
    index_version    TEXT,
    prompt_version   TEXT NOT NULL,
    verdict          TEXT NOT NULL CHECK (verdict IN ('recommend_block', 'recommend_caution', 'recommend_deploy')),
    ml_trusted       INTEGER NOT NULL CHECK (ml_trusted IN (0, 1)),
    rag_trusted      INTEGER NOT NULL CHECK (rag_trusted IN (0, 1)),
    agree            INTEGER CHECK (agree IN (0, 1)),
    trace_json       TEXT NOT NULL,
    latency_ms       INTEGER NOT NULL,
    created_at       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS approval_requests (
    request_id           INTEGER PRIMARY KEY AUTOINCREMENT,
    tracking_label       TEXT NOT NULL,
    deployment_id        TEXT NOT NULL,
    run_id               TEXT NOT NULL REFERENCES agent_runs(run_id),
    recipient_id         INTEGER NOT NULL REFERENCES notification_recipients(recipient_id),
    approval_type        TEXT NOT NULL CHECK (approval_type IN ('recommend_caution')),
    status               TEXT NOT NULL CHECK (status IN ('waiting', 'manual_review', 'guardrail_blocked', 'approved', 'rejected')),
    briefing_subject     TEXT,
    briefing_body        TEXT,
    briefing_sent_at     TEXT,
    revision_count       INTEGER NOT NULL DEFAULT 0,
    last_critique_reason TEXT,
    decided_at           TEXT,
    created_at           TEXT NOT NULL,
    CONSTRAINT uq_request_idempotency UNIQUE (deployment_id, run_id, recipient_id)
);

CREATE TABLE IF NOT EXISTS approval_decisions (
    decision_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    tracking_label   TEXT NOT NULL,
    request_id       INTEGER NOT NULL REFERENCES approval_requests(request_id),
    actor_id         TEXT NOT NULL,
    decision         TEXT NOT NULL CHECK (decision IN ('approved', 'rejected')),
    notes            TEXT,
    decided_at       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS deployment_status_log (
    log_id           INTEGER PRIMARY KEY AUTOINCREMENT,
    tracking_label   TEXT NOT NULL,
    deployment_id    TEXT NOT NULL,
    run_id           TEXT,
    ml_score         REAL,
    status           TEXT NOT NULL CHECK (status IN ('GO', 'NO_GO', 'HUMAN_APPROVAL_NEEDED', 'MANUAL_REVIEW', 'APPROVED', 'REJECTED')),
    is_latest        INTEGER NOT NULL DEFAULT 1 CHECK (is_latest IN (0, 1)),
    recorded_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS deployment_outcomes (
    outcome_id            INTEGER PRIMARY KEY AUTOINCREMENT,
    deployment_id         TEXT NOT NULL,
    actual_outcome        TEXT NOT NULL CHECK (actual_outcome IN ('SUCCESS', 'DEGRADED', 'ROLLBACK', 'FAILED')),
    time_to_failure_hours REAL,
    rollback_required     INTEGER CHECK (rollback_required IN (0, 1)),
    recorded_by           TEXT NOT NULL,
    notes                 TEXT,
    recorded_at           TEXT NOT NULL
);
"""


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds").replace("+00:00", "Z")


def _fit_text(text: str | None, max_len: int = 500) -> str | None:
    if text is None or len(text) <= max_len:
        return text
    return text[: max_len - 3] + "..."


class WorkflowStore(Protocol):
    """Persistence contract shared between SQLite (local/CI) and Azure SQL (cloud)."""

    def upsert_recipient(
        self,
        site_id: str,
        role: RecipientRole,
        email: str,
        approval_type: str = "recommend_caution",
        tracking_label: str | None = None,
    ) -> Recipient: ...

    def get_recipients(
        self, site_id: str, approval_type: str = "recommend_caution"
    ) -> list[Recipient]: ...

    def record_agent_run(self, result: OrchestratorResult) -> str: ...

    def get_agent_run(self, run_id: str) -> dict[str, Any] | None: ...

    def latest_agent_run(self, deployment_id: str) -> dict[str, Any] | None: ...

    def has_approval_request(
        self, deployment_id: str, run_id: str, recipient_id: int
    ) -> bool: ...

    def create_approval_request(
        self,
        deployment_id: str,
        run_id: str,
        recipient_id: int,
        status: ApprovalStatus,
        revision_count: int = 0,
        briefing_subject: str | None = None,
        briefing_body: str | None = None,
        briefing_sent_at: str | None = None,
        last_critique_reason: str | None = None,
        approval_type: str = "recommend_caution",
    ) -> tuple[int, str]: ...

    def list_approval_requests(
        self, deployment_id: str | None = None, status: ApprovalStatus | None = None
    ) -> list[dict[str, Any]]: ...

    def count_dispatches_since(self, hours: int = 1) -> int: ...

    def count_dispatches_for_deployment(self, deployment_id: str) -> int: ...

    def write_deployment_status(
        self,
        deployment_id: str,
        status: DeploymentStatus,
        ml_score: float | None = None,
        run_id: str | None = None,
        tracking_label: str | None = None,
    ) -> str: ...

    def get_latest_status(self, deployment_id: str) -> dict[str, Any] | None: ...

    def get_status_history(self, deployment_id: str) -> list[dict[str, Any]]: ...

    def record_decision(
        self,
        request_id: int,
        decision: DecisionValue,
        actor_id: str,
        notes: str | None = None,
    ) -> tuple[int, str]: ...

    def record_outcome(
        self,
        deployment_id: str,
        actual_outcome: str,
        recorded_by: str,
        time_to_failure_hours: float | None = None,
        rollback_required: bool | None = None,
        notes: str | None = None,
    ) -> int: ...

    def get_outcomes(self, deployment_id: str) -> list[dict[str, Any]]: ...


class SQLiteStore:
    """Zero-dependency SQLite store implementing the full 6-table workflow schema."""

    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        self._mem_conn: sqlite3.Connection | None = None
        if self.path == ":memory:":
            conn = sqlite3.connect(":memory:")
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            self._mem_conn = conn
        else:
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(_SCHEMA_SQL)

    def close(self) -> None:
        if self._mem_conn is not None:
            self._mem_conn.close()
            self._mem_conn = None

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        # Python's sqlite3 connection context manager only commits/rolls back;
        # it does not close the OS file handle (causing WinError 32 on Windows).
        if self._mem_conn is not None:
            conn = self._mem_conn
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            return

        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def upsert_recipient(
        self,
        site_id: str,
        role: RecipientRole,
        email: str,
        approval_type: str = "recommend_caution",
        tracking_label: str | None = None,
    ) -> Recipient:
        if role not in VALID_ROLES:
            raise ValueError(f"Unsupported recipient role: {role!r}")
        if approval_type not in VALID_APPROVAL_TYPES:
            raise ValueError(f"Unsupported approval_type: {approval_type!r}")
        now = _iso(_utc_now())
        label = tracking_label or f"{site_id}-{role.upper()}"
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO notification_recipients
                    (tracking_label, site_id, approval_type, role, email, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(site_id, approval_type, role)
                DO UPDATE SET email = excluded.email, tracking_label = excluded.tracking_label
                """,
                (label, site_id, approval_type, role, email.strip(), now),
            )
            row = conn.execute(
                """
                SELECT recipient_id, tracking_label, site_id, approval_type, role, email
                FROM notification_recipients
                WHERE site_id = ? AND approval_type = ? AND role = ?
                """,
                (site_id, approval_type, role),
            ).fetchone()
        return Recipient(
            recipient_id=int(row["recipient_id"]),
            site_id=str(row["site_id"]),
            approval_type=str(row["approval_type"]),
            role=row["role"],
            email=str(row["email"]),
            tracking_label=row["tracking_label"],
        )

    def get_recipients(
        self, site_id: str, approval_type: str = "recommend_caution"
    ) -> list[Recipient]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT recipient_id, tracking_label, site_id, approval_type, role, email
                FROM notification_recipients
                WHERE site_id = ? AND approval_type = ?
                ORDER BY role, recipient_id
                """,
                (site_id, approval_type),
            ).fetchall()
        return [
            Recipient(
                recipient_id=int(r["recipient_id"]),
                site_id=str(r["site_id"]),
                approval_type=str(r["approval_type"]),
                role=r["role"],
                email=str(r["email"]),
                tracking_label=r["tracking_label"],
            )
            for r in rows
        ]

    def record_agent_run(self, result: OrchestratorResult) -> str:
        total_ms = sum(t.latency_ms for t in result.traces)
        agree_val = None if result.checker.agree is None else int(result.checker.agree)
        trace_payload = json.dumps(result.to_dict(), default=str)
        now = _iso(_utc_now())
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO agent_runs (
                    run_id, deployment_id, model_run, index_version, prompt_version,
                    verdict, ml_trusted, rag_trusted, agree, trace_json, latency_ms, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    result.run_id,
                    result.deployment_id,
                    result.ml.model_run,
                    result.index_version,
                    result.prompt_version,
                    result.verdict,
                    int(result.checker.ml_trusted),
                    int(result.checker.rag_trusted),
                    agree_val,
                    trace_payload,
                    total_ms,
                    now,
                ),
            )
        return result.run_id

    def get_agent_run(self, run_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM agent_runs WHERE run_id = ?", (run_id,)
            ).fetchone()
        return dict(row) if row is not None else None

    def latest_agent_run(self, deployment_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM agent_runs
                WHERE deployment_id = ?
                ORDER BY created_at DESC, rowid DESC
                LIMIT 1
                """,
                (deployment_id,),
            ).fetchone()
        return dict(row) if row is not None else None

    def has_approval_request(
        self, deployment_id: str, run_id: str, recipient_id: int
    ) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM approval_requests
                WHERE deployment_id = ? AND run_id = ? AND recipient_id = ?
                """,
                (deployment_id, run_id, recipient_id),
            ).fetchone()
        return row is not None

    def create_approval_request(
        self,
        deployment_id: str,
        run_id: str,
        recipient_id: int,
        status: ApprovalStatus,
        revision_count: int = 0,
        briefing_subject: str | None = None,
        briefing_body: str | None = None,
        briefing_sent_at: str | None = None,
        last_critique_reason: str | None = None,
        approval_type: str = "recommend_caution",
    ) -> tuple[int, str]:
        if status not in VALID_APPROVAL_STATUSES:
            raise ValueError(f"Unsupported approval request status: {status!r}")
        now = _iso(_utc_now())
        label = f"TRK-{deployment_id}-{recipient_id}-{run_id[-6:]}"
        with self._connect() as conn:
            cursor = conn.execute(
                """
                INSERT INTO approval_requests (
                    tracking_label, deployment_id, run_id, recipient_id, approval_type,
                    status, briefing_subject, briefing_body, briefing_sent_at,
                    revision_count, last_critique_reason, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    label,
                    deployment_id,
                    run_id,
                    recipient_id,
                    approval_type,
                    status,
                    _fit_text(briefing_subject, 256),
                    briefing_body,
                    briefing_sent_at,
                    revision_count,
                    _fit_text(last_critique_reason, 500),
                    now,
                ),
            )
            request_id = int(cursor.lastrowid)
        return request_id, label

    def list_approval_requests(
        self, deployment_id: str | None = None, status: ApprovalStatus | None = None
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if deployment_id is not None:
            clauses.append("r.deployment_id = ?")
            params.append(deployment_id)
        if status is not None:
            clauses.append("r.status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT r.*, n.role, n.email, n.site_id
                FROM approval_requests r
                JOIN notification_recipients n ON n.recipient_id = r.recipient_id
                {where}
                ORDER BY r.request_id DESC
                """,
                params,
            ).fetchall()
        return [dict(row) for row in rows]

    def count_dispatches_since(self, hours: int = 1) -> int:
        cutoff = _iso(_utc_now() - timedelta(hours=hours))
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS cnt FROM approval_requests
                WHERE briefing_sent_at IS NOT NULL AND briefing_sent_at >= ?
                """,
                (cutoff,),
            ).fetchone()
        return int(row["cnt"])

    def count_dispatches_for_deployment(self, deployment_id: str) -> int:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS cnt FROM approval_requests
                WHERE deployment_id = ? AND briefing_sent_at IS NOT NULL
                """,
                (deployment_id,),
            ).fetchone()
        return int(row["cnt"])

    def write_deployment_status(
        self,
        deployment_id: str,
        status: DeploymentStatus,
        ml_score: float | None = None,
        run_id: str | None = None,
        tracking_label: str | None = None,
    ) -> str:
        if status not in VALID_DEPLOYMENT_STATUSES:
            raise ValueError(f"Invalid deployment status: {status!r}")
        now_dt = _utc_now()
        now = _iso(now_dt)
        label = tracking_label or f"TRK-{deployment_id}-{status}-{now_dt:%Y%m%d%H%M%S}"
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE deployment_status_log
                SET is_latest = 0
                WHERE deployment_id = ? AND is_latest = 1
                """,
                (deployment_id,),
            )
            conn.execute(
                """
                INSERT INTO deployment_status_log
                    (tracking_label, deployment_id, run_id, ml_score, status, is_latest, recorded_at)
                VALUES (?, ?, ?, ?, ?, 1, ?)
                """,
                (label, deployment_id, run_id, ml_score, status, now),
            )
        return label

    def get_latest_status(self, deployment_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM deployment_status_log
                WHERE deployment_id = ? AND is_latest = 1
                ORDER BY log_id DESC LIMIT 1
                """,
                (deployment_id,),
            ).fetchone()
        return dict(row) if row is not None else None

    def get_status_history(self, deployment_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM deployment_status_log
                WHERE deployment_id = ?
                ORDER BY log_id ASC
                """,
                (deployment_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def record_decision(
        self,
        request_id: int,
        decision: DecisionValue,
        actor_id: str,
        notes: str | None = None,
    ) -> tuple[int, str]:
        if decision not in VALID_DECISIONS:
            raise ValueError(f"Invalid decision value: {decision!r}")
        if not actor_id.strip():
            raise ValueError("actor_id must be non-empty")
        now_dt = _utc_now()
        now = _iso(now_dt)
        mapped_status: DeploymentStatus = "APPROVED" if decision == "approved" else "REJECTED"
        with self._connect() as conn:
            req = conn.execute(
                "SELECT request_id, deployment_id, run_id FROM approval_requests WHERE request_id = ?",
                (request_id,),
            ).fetchone()
            if req is None:
                raise ValueError(f"No approval_requests row found for request_id={request_id}")
            deployment_id = str(req["deployment_id"])
            run_id = req["run_id"]
            label = f"DEC-{deployment_id}-{request_id}-{now_dt:%Y%m%d%H%M%S}"
            cursor = conn.execute(
                """
                INSERT INTO approval_decisions
                    (tracking_label, request_id, actor_id, decision, notes, decided_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (label, request_id, actor_id.strip(), decision, _fit_text(notes, 500), now),
            )
            decision_id = int(cursor.lastrowid)
            conn.execute(
                """
                UPDATE approval_requests
                SET status = ?, decided_at = ?
                WHERE request_id = ?
                """,
                (decision, now, request_id),
            )
            conn.execute(
                """
                UPDATE deployment_status_log
                SET is_latest = 0
                WHERE deployment_id = ? AND is_latest = 1
                """,
                (deployment_id,),
            )
            conn.execute(
                """
                INSERT INTO deployment_status_log
                    (tracking_label, deployment_id, run_id, ml_score, status, is_latest, recorded_at)
                VALUES (?, ?, ?, NULL, ?, 1, ?)
                """,
                (label, deployment_id, run_id, mapped_status, now),
            )
        return decision_id, label

    def record_outcome(
        self,
        deployment_id: str,
        actual_outcome: str,
        recorded_by: str,
        time_to_failure_hours: float | None = None,
        rollback_required: bool | None = None,
        notes: str | None = None,
    ) -> int:
        if actual_outcome not in ALLOWED_OUTCOMES:
            raise ValueError(
                f"Invalid actual_outcome {actual_outcome!r}; allowed: {sorted(ALLOWED_OUTCOMES)}"
            )
        if not recorded_by.strip():
            raise ValueError("recorded_by must be non-empty")
        now = _iso(_utc_now())
        rollback_int = None if rollback_required is None else int(bool(rollback_required))
        with self._connect() as conn:
            cursor = conn.execute(
                """
                INSERT INTO deployment_outcomes (
                    deployment_id, actual_outcome, time_to_failure_hours,
                    rollback_required, recorded_by, notes, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    deployment_id,
                    actual_outcome,
                    time_to_failure_hours,
                    rollback_int,
                    recorded_by.strip(),
                    _fit_text(notes, 500),
                    now,
                ),
            )
            return int(cursor.lastrowid)

    def get_outcomes(self, deployment_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM deployment_outcomes
                WHERE deployment_id = ?
                ORDER BY outcome_id ASC
                """,
                (deployment_id,),
            ).fetchall()
        return [dict(row) for row in rows]


def store_from_uri(uri: str | None = None) -> WorkflowStore:
    """Resolve `FIRMAWARE_WORKFLOW_DB_URI` (defaults to local SQLite)."""
    resolved = uri or os.getenv("FIRMAWARE_WORKFLOW_DB_URI") or DEFAULT_WORKFLOW_DB_URI
    if resolved == "sqlite:///:memory:":
        return SQLiteStore(":memory:")
    if resolved.startswith("sqlite:///"):
        return SQLiteStore(resolved.removeprefix("sqlite:///"))
    if resolved.startswith("azuresql://"):
        raise NotImplementedError(
            "AzureSQLStore ships in Phase A4; use sqlite:/// for local and offline runs."
        )
    raise ValueError(f"Unsupported workflow store URI: {resolved!r}")
