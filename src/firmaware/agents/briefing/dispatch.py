"""Actuation guardrails and pluggable email dispatch for Decision Briefings.

Closes FirmGuard finding A20: outbound email is the first component that
touches the outside world, so every send passes four deterministic checks:
  1. Kill switch (`FIRMAWARE_ACTUATION_ENABLED`, default false).
  2. Recipient allowlist (exact addresses or domains).
  3. Idempotency (one request per `(deployment_id, run_id, recipient_id)`).
  4. Rate cap (global hourly cap + per-deployment cap).
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from ..contracts import BriefingDraft, Recipient
from ..store import WorkflowStore


@dataclass(frozen=True)
class GuardrailConfig:
    actuation_enabled: bool = False
    allowed_domains: frozenset[str] = frozenset()
    allowed_recipients: frozenset[str] = frozenset()
    max_emails_per_hour: int = 20
    max_emails_per_deployment: int = 5


def _parse_csv_set(raw: str | None) -> frozenset[str]:
    if not raw:
        return frozenset()
    return frozenset(item.strip().lower() for item in raw.split(",") if item.strip())


def guardrail_config_from_env() -> GuardrailConfig:
    enabled = os.getenv("FIRMAWARE_ACTUATION_ENABLED", "false").strip().lower() in {
        "1",
        "true",
        "yes",
    }
    return GuardrailConfig(
        actuation_enabled=enabled,
        allowed_domains=_parse_csv_set(os.getenv("FIRMAWARE_ALLOWED_RECIPIENT_DOMAINS")),
        allowed_recipients=_parse_csv_set(os.getenv("FIRMAWARE_ALLOWED_RECIPIENTS")),
        max_emails_per_hour=int(os.getenv("FIRMAWARE_MAX_EMAILS_PER_HOUR", "20")),
        max_emails_per_deployment=int(os.getenv("FIRMAWARE_MAX_EMAILS_PER_DEPLOYMENT", "5")),
    )


class EmailBackend(Protocol):
    name: str
    is_external: bool

    def send(
        self,
        recipient: Recipient,
        draft: BriefingDraft,
        deployment_id: str,
        run_id: str,
        prompt_version: str,
    ) -> str: ...


class SimulatedEmailSink:
    """Offline dry-run sink writing briefings to local text files."""

    name = "simulated_file"
    is_external = False

    def __init__(self, output_dir: Path | str = Path("outputs") / "simulated_emails") -> None:
        self.output_dir = Path(output_dir)

    def send(
        self,
        recipient: Recipient,
        draft: BriefingDraft,
        deployment_id: str,
        run_id: str,
        prompt_version: str,
    ) -> str:
        self.output_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        safe_email = recipient.email.replace("@", "_at_").replace("/", "_")
        path = self.output_dir / f"{deployment_id}_{recipient.role}_{safe_email}_{stamp}.txt"
        content = (
            f"To: {recipient.email}\n"
            f"Role: {recipient.role}\n"
            f"Site: {recipient.site_id}\n"
            f"Deployment: {deployment_id}\n"
            f"Run-ID: {run_id}\n"
            f"Prompt-Version: {prompt_version}\n"
            f"Subject: {draft.subject}\n\n"
            f"{draft.body}\n"
        )
        path.write_text(content, encoding="utf-8", newline="\n")
        return str(path)


class AzureEmailSink:
    """Keyless Azure Communication Services Email sink using Entra Managed Identity.

    Lazily imports `azure.communication.email` and `azure.identity` only when
    sending so `src/firmaware/agents/` stays free of cloud SDK imports at
    module load time. No ACS access key is ever used or accepted.
    """

    name = "azure_communication_email"
    is_external = True

    def __init__(
        self,
        endpoint: str,
        sender_address: str,
        client: Any | None = None,
    ) -> None:
        if not endpoint.strip():
            raise ValueError("FIRMAWARE_ACS_ENDPOINT must be non-empty")
        if "@" not in sender_address:
            raise ValueError(f"Invalid FIRMAWARE_ACS_SENDER_ADDRESS: {sender_address!r}")
        self.endpoint = endpoint.strip()
        self.sender_address = sender_address.strip()
        self._client = client

    def _get_client(self) -> Any:
        if self._client is not None:
            return self._client
        from azure.communication.email import EmailClient
        from azure.identity import DefaultAzureCredential

        self._client = EmailClient(self.endpoint, DefaultAzureCredential())
        return self._client

    def send(
        self,
        recipient: Recipient,
        draft: BriefingDraft,
        deployment_id: str,
        run_id: str,
        prompt_version: str,
    ) -> str:
        client = self._get_client()
        message = {
            "senderAddress": self.sender_address,
            "recipients": {"to": [{"address": recipient.email}]},
            "content": {
                "subject": draft.subject,
                "plainText": (
                    f"{draft.body}\n\n"
                    f"---\n"
                    f"Deployment: {deployment_id} | Site: {recipient.site_id} | "
                    f"Role: {recipient.role} | Run: {run_id} | Prompt: {prompt_version}\n"
                ),
            },
        }
        poller = client.begin_send(message)
        result = poller.result()
        msg_id = result.get("id") if isinstance(result, dict) else getattr(result, "id", None)
        status = result.get("status") if isinstance(result, dict) else getattr(result, "status", "sent")
        return f"acs:{status}:{msg_id or 'unknown'}"


def email_backend_from_env(
    simulated_dir: Path | str = Path("outputs") / "simulated_emails",
    use_simulated: bool = True,
) -> EmailBackend:
    """Return `SimulatedEmailSink` by default, or keyless `AzureEmailSink` when opted in."""
    if not use_simulated:
        endpoint = os.getenv("FIRMAWARE_ACS_ENDPOINT", "").strip()
        sender = os.getenv("FIRMAWARE_ACS_SENDER_ADDRESS", "").strip()
        if endpoint and sender:
            return AzureEmailSink(endpoint=endpoint, sender_address=sender)
    return SimulatedEmailSink(simulated_dir)


def _recipient_allowed(email: str, config: GuardrailConfig, is_external: bool) -> bool:
    normalized = email.strip().lower()
    if "@" not in normalized:
        return False
    domain = normalized.rsplit("@", maxsplit=1)[1]
    if not config.allowed_recipients and not config.allowed_domains:
        # Fail closed on external email backends: never send to arbitrary
        # addresses unless an explicit allowlist is configured.
        return not is_external
    return normalized in config.allowed_recipients or domain in config.allowed_domains


def check_guardrails(
    recipient: Recipient,
    deployment_id: str,
    run_id: str,
    store: WorkflowStore,
    config: GuardrailConfig,
    is_external: bool,
) -> list[str]:
    """Return all guardrail violations blocking dispatch (empty list == allowed)."""
    violations: list[str] = []
    if is_external and not config.actuation_enabled:
        violations.append(
            "kill switch active (FIRMAWARE_ACTUATION_ENABLED=false); external email blocked"
        )
    if not _recipient_allowed(recipient.email, config, is_external=is_external):
        violations.append(
            f"recipient {recipient.email!r} is not in allowed_recipients or allowed_domains"
        )
    if store.has_approval_request(deployment_id, run_id, recipient.recipient_id):
        violations.append(
            f"duplicate request for ({deployment_id}, {run_id}, recipient_id={recipient.recipient_id})"
        )
    hourly_count = store.count_dispatches_since(hours=1)
    if hourly_count >= config.max_emails_per_hour:
        violations.append(
            f"hourly dispatch rate cap reached ({hourly_count}/{config.max_emails_per_hour})"
        )
    dep_count = store.count_dispatches_for_deployment(deployment_id)
    if dep_count >= config.max_emails_per_deployment:
        violations.append(
            f"per-deployment dispatch cap reached ({dep_count}/{config.max_emails_per_deployment})"
        )
    return violations
