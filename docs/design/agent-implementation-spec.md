# Spec — FirmAware Agentic Workflow: Core Package, Briefing Graph, Workflow Store & Azure Integration

> Implementation specification for a coding agent. Builds the architecture locked in `docs/design/agent-plan.md` (v1.0). Self-contained; where silent, choose the simplest fail-closed option and record it in `docs/design/agent-plan.md` or `infra/azure/README.md`.
> Version 1.0 · 2026-12-25 · Existing ML (`src/firmaware/{schema,features,transform,train,model,predict}.py`), RAG (`src/firmaware/rag/`), and GCP (`infra/gcp/`, `deploy/gcp/`) behavior must stay untouched and passing.

---

## 0. Non-negotiables (every item is an acceptance test in §10)

1. **Cloud-agnostic `src/firmaware/agents/`.** Zero cloud SDK imports (`azure.*`, `pyodbc`, `google.*`, `anthropic`, `langgraph` outside `briefing/graph.py`) at module top level. All unit tests run offline with zero credentials and zero network calls.
2. **Zero secrets or keys anywhere.** No API keys, no Oracle wallets, no SendGrid keys, no SQL passwords in code, Terraform, or Container Apps `secrets`. Azure SQL and Azure Communication Services authenticate exclusively via `DefaultAzureCredential` / Managed Identity (`azuread_authentication_only = true`).
3. **Deterministic authority boundary.** `decide_verdict()` is plain Python, never an LLM call. Physical deploy approval (`APPROVED` / `REJECTED`) is written only by an authenticated human (UI or CLI), never by an agent.
4. **No native tool-calling assumption.** Every structured LLM call goes through `structured.generate_structured()` over `firmaware.rag.generate.Generator` (JSON envelope + schema validation + 1 repair retry), so it runs cleanly on Foundry `Llama-3.3-70B-Instruct` (`Tool calling: No, Response formats: Text`) as well as Claude.
5. **Fail closed everywhere.** Missing upstream specialist state raises `OrchestratorError`; invalid JSON envelopes after 1 retry fail closed; briefing drafts failing critique after 2 revisions log `manual_review` and send **0 emails**; actuation guardrails default to blocked (`FIRMAWARE_ACTUATION_ENABLED=false`).
6. **Public `app.py` stays read-only.** `FIRMAWARE_WORKFLOW_MODE` defaults to `readonly`. Operator write actions (`brief`, `decide`, `outcome`) refuse to activate unless Entra ID auth is present (or invoked explicitly via CLI).
7. **Append-only audit spines.** `agent_runs`, `approval_decisions`, `deployment_status_log`, and `deployment_outcomes` never delete or overwrite historical rows. `deployment_status_log` flips prior `is_latest=1` to `0` and inserts a new row inside one transaction.

---

## 1. Deliverables

```text
pyproject.toml                         add optional extra `agents` (langgraph pinned) +
                                       lazy Azure workflow deps in `azure` (or `azure-workflow`)
src/firmaware/agents/
  __init__.py
  __main__.py                          CLI: assess | brief | seed-recipients | decide | outcome | status | eval
  contracts.py                         Frozen dataclasses + OrchestratorError + ActuationBlockedError
  structured.py                        generate_structured() over Generator (JSON envelope + validator + 1 retry)
  prompts.py                           All prompt templates + deterministic PROMPT_VERSION sha256[:12]
  specialists/
    __init__.py
    ml.py                              run_ml_specialist()
    policy.py                          run_policy_specialist()
    rag.py                             run_rag_specialist() (wraps firmaware.rag + optional 1-hop refine)
  checker.py                           run_checker() (symmetric ML OOD + RAG trust + agreement)
  orchestrator.py                      decide_verdict() + run_orchestrator() (plain Python + 2 guard checks)
  briefing/
    __init__.py
    prioritizer.py                     prioritize_evidence()
    drafter.py                         draft_briefing()
    critique.py                        deterministic_briefing_checks() + critique_briefing()
    graph.py                           LangGraph StateGraph cyclic draft <-> critique loop
    dispatch.py                        ActuationGuardrails + SimulatedEmailSink + lazy AzureEmailSink
  store.py                             WorkflowStore protocol + SQLiteStore + lazy AzureSQLStore
  evaluate.py                          Fixed-probe deterministic + live Foundry evaluation harness

infra/azure/modules/workflow/          (Phase A4) Azure SQL Serverless Entra-only, ACS Email, RBAC, diagnostics
infra/azure/main.tf                    wire module "workflow" (count-gated / env-flagged for rollout)
deploy/azure/
  security_check.sh                    add SQL Entra-only, ACS keyless, and actuation kill-switch checks
  smoke_test_workflow.sh               (Phase A4/A5) post-deploy workflow verification
app.py                                 (Phase A5) read-only specialist/status panels + Entra-gated operator controls
tests/
  test_agents_orchestrator.py
  test_agents_briefing.py
  test_agents_store.py
  test_agents_eval.py
  test_azure_deployment.py             extended in Phase A4 for modules/workflow/
```

---

## 2. Core Contracts (`src/firmaware/agents/contracts.py`)

All specialist and orchestrator outputs are immutable dataclasses serializable via `dataclasses.asdict()`:

- **`MLAssessment`**:
  - `deployment_id: str`, `site_id: str`, `vendor_name: str`, `device_type: str`
  - `prediction: Literal["GO", "NO_GO"]`, `risk_band: Literal["LOW", "MEDIUM", "HIGH"]`
  - `probability: float`, `threshold: float`, `model_run: str`
  - `unseen_categories: dict[str, str]` (parsed from the score row's JSON column)
  - `active_flags: list[str]` (using `firmaware.rag.flags` vocabulary so ML/Policy/RAG speak one language)
  - `context_block: str` (rendered by `firmaware.rag.explain.context_block` — single source of truth)
- **`PolicyRuleMatch`**: `doc_id: str`, `chunk_id: str`, `site_criticality_scope: str`, `matched_flags: list[str]`, `verbatim_text: str`, `severity: Literal["hard_block", "human_approval", "advisory"]`.
- **`PolicyAssessment`**:
  - `deployment_id: str`, `site_criticality: str`
  - `matches: list[PolicyRuleMatch]`
  - `hard_block: bool`, `requires_human_approval: bool`, `reasons: list[str]`
- **`RAGAssessment`**:
  - `deployment_id: str`, `verdict: str` (`insufficient_evidence | low_confidence | concern_found | no_flag_evidence`)
  - `reasons: list[str]`, `matched_chunks: int`, `distinct_docs: int`, `mean_score: float | None`
  - `grounded_flags: list[str]`, `queries_run: list[str]`, `refinement_hops: int` (0 or 1)
  - `evidence_hits: list[Hit]`, `all_routes: dict[str, list[Hit]]`
  - `explanation: str | None`, `withheld: str | None`, `grounding_checks: dict`
  - `has_external_provenance: bool` (True iff any matched hit has `provenance == "external_sourced"`)
- **`CheckerAssessment`**:
  - `deployment_id: str`
  - `ml_trusted: bool`, `ml_trust_reasons: list[str]`
  - `rag_trusted: bool`, `rag_trust_reasons: list[str]`
  - `agree: bool | None`, `agreement_reason: str`
  - `independent_corroboration: bool` (False when `has_external_provenance` is False)
- **`OrchestratorResult`**:
  - `run_id: str`, `deployment_id: str`, `prompt_version: str`, `index_version: str | None`
  - `verdict: Literal["recommend_block", "recommend_caution", "recommend_deploy"]`
  - `verdict_reasons: list[str]` (deterministic rule trace explaining *which* rule fired)
  - `summary: str | None`, `summary_withheld: str | None`
  - `ml: MLAssessment`, `policy: PolicyAssessment`, `rag: RAGAssessment`, `checker: CheckerAssessment`
  - `traces: list[StepTrace]`
- **`OrchestratorError(RuntimeError)`**: raised on guard-check failure naming the exact missing upstream step.
- **`ActuationBlockedError(RuntimeError)`**: raised/recorded when kill switch, allowlist, idempotency, or rate cap blocks external dispatch.

---

## 3. Structured Generation & Prompt Versioning (`structured.py`, `prompts.py`)

### 3.1 `generate_structured()`
```python
def generate_structured(
    generator: Generator,
    system_prompt: str,
    user_prompt: str,
    required_fields: dict[str, type | tuple[type, ...]],
    validator: Callable[[dict[str, Any]], list[str]] | None = None,
    max_retries: int = 1,
) -> StructuredResult: ...
```
- Requests a single JSON object with no surrounding prose.
- Extracts the outermost `{...}` JSON block, parses with `json.loads`, checks required field types and optional domain `validator` (e.g., enum bounds, non-empty reason when `passed=False`).
- On parse or validation failure, retries at most once with the exact error message appended (`"Your previous response failed validation: <errors>. Return only valid JSON."`).
- If still invalid after `max_retries`, returns `StructuredResult(data=None, error=..., raw_text=..., attempts=2)` — caller fails closed.
- Reuses `firmaware.rag.generate.Generator` (`FoundryGenerator`, `ClaudeGenerator`, or test fakes) with zero new LLM client code.

### 3.2 `prompts.py`
- Holds every agent prompt as named constants:
  - `RAG_REFINE_PROMPT`
  - `CHECKER_AGREEMENT_PROMPT`
  - `ORCHESTRATOR_SUMMARY_PROMPT`
  - `BRIEFING_PRIORITIZE_PROMPT`
  - `BRIEFING_DRAFT_PROMPT`
  - `BRIEFING_CRITIQUE_PROMPT`
- Computes `PROMPT_VERSION = hashlib.sha256(...).hexdigest()[:12]` over all prompt constants so every `agent_runs` row pins the exact prompt text that produced it.

---

## 4. Assessment Specialists, Checker & Orchestrator (Phase A1)

### 4.1 ML Specialist (`specialists/ml.py`)
- Pure deterministic read + contract assembly (0 LLM calls by default — code renders facts via `context_block`, avoiding the S17 defect where ML Specialist invented "solid test history").
- Joins the target `deployment_id` across the validated upcoming row (via `firmaware.rag.flags.deployment_flags`) and the latest scored row (`risk_probability`, `risk_prediction`, `risk_band`, `unseen_categories`, `model_run`) plus `threshold` from `metadata.json`.
- Raises `ContractViolation` if `deployment_id` is missing from scores or upcoming data.

### 4.2 Policy Specialist (`specialists/policy.py`)
- Pure deterministic lookup (0 LLM calls) using `routes["policy"]` from `firmaware.rag.retrieval` (exact `site_criticality_scope` match + active-flag keyword match, rule chunks ranked before collapsed PDFs).
- Classifies each matched verbatim policy chunk using explicit keyword patterns over its rule text (never paraphrasing or dropping the attached Exception Process):
  - `hard_block`: explicit prohibition / block-deployment clause (e.g., unapproved emergency Tier-1 / mandatory block without exception).
  - `human_approval`: explicit approval / sign-off / review requirement (e.g., CAB, security lead, or site manager approval).
  - `advisory`: matched informational policy without block/approval trigger.
- Returns verbatim chunk text and `doc_id`s so operators always see the exact rule and its Exception Process.

### 4.3 RAG Specialist (`specialists/rag.py`)
- Hop 0: calls `firmaware.rag.retrieval.retrieve(row, flags, records, backend)` and `firmaware.rag.gate.assess(routes["evidence"], vendor, flags, config)`.
- **Out-of-corpus refusal (`insufficient_evidence`):** returns immediately at hop 0 with **0 LLM calls** (Moxa guarantee).
- **Optional 1-hop refinement (`low_confidence` on an in-corpus vendor only):**
  - Only runs if `enable_refinement=True`, `generator is not None`, and `assessment.verdict == "low_confidence"` (i.e., vendor *exists* in corpus, but first query missed enough chunks/docs/flags).
  - Calls `generate_structured(RAG_REFINE_PROMPT)` to propose one refined vendor-scoped query targeting the ungrounded flags/reasons.
  - Re-queries `backend.search(refined_query, vendor_evidence_doc_ids, k)` — strictly vendor-filtered so out-of-vendor chunks can never enter — merges deduplicated hits by `chunk_id`, and re-runs `gate.assess`.
  - Hard cap: `max_refinement_hops = 1`.
- Explanation generation: if `verdict in {"concern_found", "no_flag_evidence"}` and `generator is not None`, delegates to `firmaware.rag.explain` / `generate` so all existing `withhold_reasons()` grounding checks apply identically.

### 4.4 Symmetric Checker (`checker.py`)
Validator, never a third opinion. Reads only `MLAssessment` and `RAGAssessment` (including raw `evidence_hits`). Does not retrieve or score.
1. **ML trust check (deterministic):**
   - `ml_trusted = False` if `unseen_categories` contains `vendor_name` or `device_type` (ML extrapolated on unseen equipment, e.g., Moxa), or if any non-empty `unseen_categories` is flagged under strict mode.
2. **RAG trust check (deterministic, independent re-derivation):**
   - Independently re-runs `firmaware.rag.gate.assess(rag.evidence_hits, ml.vendor_name, ml.active_flags, config)` rather than trusting `rag.verdict` blindly.
   - `rag_trusted = (rechecked.verdict in {"concern_found", "no_flag_evidence"})`.
   - `independent_corroboration = rag.has_external_provenance`.
3. **Agreement check (1 structured LLM call, conditionally skipped):**
   - Skipped (`agree = None`) whenever `not rag_trusted` OR `rag.verdict == "no_flag_evidence"` OR `rag.withheld is not None` OR `generator is None` — stating plainly why no comparison was possible.
   - Otherwise calls `generate_structured(CHECKER_AGREEMENT_PROMPT)` returning `{"agree": bool, "reasoning": str}` (max 2 sentences, no unprovided numbers).

### 4.5 Assessment Orchestrator (`orchestrator.py`)
- Plain Python, sequential: `ML → [Guard 1] → Policy → RAG → [Guard 2] → Checker → decide_verdict() → summary`.
- **Guard 1 (before Policy/RAG):** asserts `ml is not None` and `ml.deployment_id` / `ml.vendor_name` present, else raises `OrchestratorError("Stopped before RAG: missing MLAssessment")`.
- **Guard 2 (before Checker):** asserts `ml is not None` and `rag is not None`, else raises `OrchestratorError("Stopped before Checker: missing MLAssessment or RAGAssessment")`.
- **Verdict rules (`decide_verdict` — deterministic Python, evaluated in exact order):**
  1. `ml.prediction == "NO_GO"` or `policy.hard_block` → `"recommend_block"`
  2. `not checker.ml_trusted` or `not checker.rag_trusted` → `"recommend_caution"`
  3. `checker.agree is False` or `policy.requires_human_approval` → `"recommend_caution"`
  4. Otherwise → `"recommend_deploy"`
- **Verdict summary:** renders deterministic fact header in code; optional LLM prose summary passes `withhold_reasons()` (zero numbers outside `FG-DOC-*` IDs, zero policy paraphrases). If withheld or `generator is None`, falls back cleanly to the deterministic verdict reasons.

---

## 5. Decision Briefing Agent (`src/firmaware/agents/briefing/`, Phase A2)

Activates **only** when `orchestrator_result.verdict == "recommend_caution"`. For `recommend_deploy` and `recommend_block`, writes `GO` / `NO_GO` to `deployment_status_log` and exits immediately with status `"skipped"`.

### 5.1 LangGraph State Machine (`briefing/graph.py`)
- `langgraph` is imported lazily inside `build_briefing_graph()` (declared in `pyproject.toml` under `[project.optional-dependencies] agents = ["langgraph>=1.0,<2"]`).
- Runs once per recipient returned by `store.get_recipients(site_id, "recommend_caution")` (roles: `security_lead`, `site_manager`).
- **State (`BriefingState` TypedDict):**
  - Inputs: `orchestrator_result`, `role`, `recipient_email`, `recipient_id`, `max_revisions` (default `2`)
  - Working state: `prioritized` (`ranked_points`, `gap_note`), `draft` (`subject`, `body`), `det_violations`, `critique` (`passed`, `reason`), `revision_count`, `history`, `outcome` (`ready_to_send | manual_review | error`)
- **Nodes & Edges:**
  1. `prioritize_node`: calls `prioritize_evidence(orchestrator_result, role, writer_gen)` → `{ranked_points, gap_note}`. Role guidance is fixed in `prompts.py`:
     - `security_lead`: CVSS, protocol mismatch, kernel/bootloader touch, ML/RAG trust & conflict first; maintenance timing last.
     - `site_manager`: maintenance window, deployment type (emergency), site criticality, downtime/rollback runbook availability first; CVE/protocol internals last.
  2. `draft_node`: calls `draft_briefing(prioritized, orchestrator_result, role, writer_gen, critique_feedback)` → `{subject, body}`. Body: 3–4 sentences, single paragraph, plain operational language, zero bullet points, zero numbers not in rendered case facts.
  3. `det_check_node` (0 ms, deterministic): verifies non-empty subject/body, mentions `deployment_id` and `vendor_name`, 2–5 sentences, no bullets, no stray numbers absent from `context_block`, no policy-obligation paraphrases, and if `not checker.ml_trusted` or `not checker.rag_trusted` the draft does not claim full confidence/verified coverage.
     - Conditional edge: violations present → `revise_node`; clean → `critique_node`.
  4. `critique_node`: calls `critique_briefing(draft, orchestrator_result, role, critic_gen)` using the **cross-model critic** (`judge_from_env()` when configured, else fallback to `writer_gen` with a warning flag). Audits 4 rules: (1) no fabrication, (2) no key evidence or gap omitted, (3) certainty matches ML band/probability and RAG verdict, (4) Checker trust and agreement status addressed. Returns `{passed: bool, reason: str}`.
     - Conditional edge: `passed == True` → `END` (`outcome = "ready_to_send"`); `passed == False` → `revise_node`.
  5. `revise_node`: if `revision_count < max_revisions`, increments `revision_count`, stores `critique_feedback`, routes back to `draft_node`; else sets `outcome = "manual_review"` and routes to `END`.

### 5.2 Actuation Guardrails & Email Dispatch (`briefing/dispatch.py`)
Every `ready_to_send` briefing passes 4 hard checks in order before touching `EmailBackend.send()`:
1. **Kill switch:** `FIRMAWARE_ACTUATION_ENABLED` (default `"false"`). When false, real external email backends refuse to send and either route to `SimulatedEmailSink` (in local/dry-run mode) or record `status = "guardrail_blocked"` (in Azure prod/dev when real delivery was requested).
2. **Recipient allowlist:** `FIRMAWARE_ALLOWED_RECIPIENT_DOMAINS` (comma-separated domains) or `FIRMAWARE_ALLOWED_RECIPIENTS` (exact emails). Any address not matching is rejected with `guardrail_blocked`.
3. **Idempotency:** Queries `store.has_approval_request(deployment_id, run_id, recipient_id)`. Duplicate sends for the same run are skipped cleanly.
4. **Rate cap:** Queries `store.count_dispatches_since(hours=1)` against `FIRMAWARE_MAX_EMAILS_PER_HOUR` (default `20`) and per-deployment cap `FIRMAWARE_MAX_EMAILS_PER_DEPLOYMENT` (default `5`). Exceeding either records `guardrail_blocked`.

Backends:
- `SimulatedEmailSink`: writes `{output_dir}/{deployment_id}_{role}_{timestamp}.txt` with headers (`To`, `Subject`, `Run-ID`, `Prompt-Version`) and body. Default offline backend.
- `AzureEmailSink`: lazily imports `azure.communication.email.EmailClient` and `azure.identity.DefaultAzureCredential`, configured via `FIRMAWARE_ACS_ENDPOINT` and `FIRMAWARE_ACS_SENDER_ADDRESS` (zero keys).

---

## 6. Workflow State Schema (`src/firmaware/agents/store.py`)

Identical logical schema in `SQLiteStore` (local/CI) and `AzureSQLStore` (Azure SQL Serverless, Entra-only):

```sql
CREATE TABLE notification_recipients (
    recipient_id     INTEGER PRIMARY KEY AUTOINCREMENT, -- IDENTITY(1,1) in T-SQL
    tracking_label   VARCHAR(64),
    site_id          VARCHAR(32)  NOT NULL,
    approval_type    VARCHAR(32)  NOT NULL CHECK (approval_type IN ('recommend_caution')),
    role             VARCHAR(32)  NOT NULL CHECK (role IN ('security_lead', 'site_manager')),
    email            VARCHAR(128) NOT NULL,
    created_at       TIMESTAMP    NOT NULL,
    CONSTRAINT uq_site_type_role UNIQUE (site_id, approval_type, role)
);

CREATE TABLE agent_runs (
    run_id           VARCHAR(64)  PRIMARY KEY,
    deployment_id    VARCHAR(32)  NOT NULL,
    model_run        VARCHAR(64)  NOT NULL,
    index_version    VARCHAR(64),
    prompt_version   VARCHAR(32)  NOT NULL,
    verdict          VARCHAR(32)  NOT NULL CHECK (verdict IN ('recommend_block', 'recommend_caution', 'recommend_deploy')),
    ml_trusted       INTEGER      NOT NULL CHECK (ml_trusted IN (0, 1)),
    rag_trusted      INTEGER      NOT NULL CHECK (rag_trusted IN (0, 1)),
    agree            INTEGER      CHECK (agree IN (0, 1)), -- NULL when no comparison possible
    trace_json       TEXT         NOT NULL,
    latency_ms       INTEGER      NOT NULL,
    created_at       TIMESTAMP    NOT NULL
);

CREATE TABLE approval_requests (
    request_id           INTEGER PRIMARY KEY AUTOINCREMENT,
    tracking_label       VARCHAR(64)  NOT NULL,
    deployment_id        VARCHAR(32)  NOT NULL,
    run_id               VARCHAR(64)  NOT NULL REFERENCES agent_runs(run_id),
    recipient_id         INTEGER      NOT NULL REFERENCES notification_recipients(recipient_id),
    approval_type        VARCHAR(32)  NOT NULL CHECK (approval_type IN ('recommend_caution')),
    status               VARCHAR(32)  NOT NULL CHECK (status IN ('waiting', 'manual_review', 'guardrail_blocked', 'approved', 'rejected')),
    briefing_subject     VARCHAR(256),
    briefing_body        TEXT,
    briefing_sent_at     TIMESTAMP,
    revision_count       INTEGER      NOT NULL DEFAULT 0,
    last_critique_reason VARCHAR(500),
    decided_at           TIMESTAMP,
    created_at           TIMESTAMP    NOT NULL,
    CONSTRAINT uq_request_idempotency UNIQUE (deployment_id, run_id, recipient_id)
);

CREATE TABLE approval_decisions (
    decision_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    tracking_label   VARCHAR(64)  NOT NULL,
    request_id       INTEGER      NOT NULL REFERENCES approval_requests(request_id),
    actor_id         VARCHAR(128) NOT NULL, -- Entra UPN/oid or CLI operator id
    decision         VARCHAR(16)  NOT NULL CHECK (decision IN ('approved', 'rejected')),
    notes            VARCHAR(500),
    decided_at       TIMESTAMP    NOT NULL
);

CREATE TABLE deployment_status_log (
    log_id           INTEGER PRIMARY KEY AUTOINCREMENT,
    tracking_label   VARCHAR(64)  NOT NULL,
    deployment_id    VARCHAR(32)  NOT NULL,
    run_id           VARCHAR(64),
    ml_score         DECIMAL(5,4),
    status           VARCHAR(32)  NOT NULL CHECK (status IN ('GO', 'NO_GO', 'HUMAN_APPROVAL_NEEDED', 'MANUAL_REVIEW', 'APPROVED', 'REJECTED')),
    is_latest        INTEGER      NOT NULL DEFAULT 1 CHECK (is_latest IN (0, 1)),
    recorded_at      TIMESTAMP    NOT NULL
);

CREATE TABLE deployment_outcomes (
    outcome_id            INTEGER PRIMARY KEY AUTOINCREMENT,
    deployment_id         VARCHAR(32) NOT NULL,
    actual_outcome        VARCHAR(32) NOT NULL CHECK (actual_outcome IN ('SUCCESS', 'DEGRADED', 'ROLLBACK', 'FAILED')),
    time_to_failure_hours FLOAT,
    rollback_required     INTEGER     CHECK (rollback_required IN (0, 1)),
    recorded_by           VARCHAR(128) NOT NULL,
    notes                 VARCHAR(500),
    recorded_at           TIMESTAMP   NOT NULL
);
```

Transaction rule for `write_deployment_status()`: within one DB transaction, `UPDATE deployment_status_log SET is_latest = 0 WHERE deployment_id = ? AND is_latest = 1` followed by `INSERT ... is_latest = 1`. On error, roll back completely.

---

## 7. CLI Surface (`python -m firmaware.agents`)

| Command | Behavior | Exit codes |
|---|---|---|
| `assess <deployment_id> [--no-refine] [--out path]` | Runs Assessment Orchestrator, prints Specialist/Policy/RAG/Checker/Verdict cards, logs `agent_runs` + `deployment_status_log` (`GO`/`NO_GO`/`HUMAN_APPROVAL_NEEDED`). | `0` ok, `1` error, `2` missing data/backend |
| `brief <deployment_id> [--run-id id] [--simulate]` | Runs Decision Briefing Agent on `recommend_caution` (reuses `run_id` if given; skips cleanly on `deploy`/`block`). | `0` ok/skipped, `1` error |
| `seed-recipients --file path` | Idempotently upserts `notification_recipients` from YAML/CSV. | `0` ok, `1` error |
| `decide <request_id> --decision approved\|rejected --actor <id> [--notes text]` | Writes `approval_decisions`, updates `approval_requests.status`, appends `APPROVED`/`REJECTED` to `deployment_status_log`. | `0` ok, `1` error |
| `outcome <deployment_id> --actual SUCCESS\|DEGRADED\|ROLLBACK\|FAILED --actor <id>` | Appends post-deployment truth to `deployment_outcomes`. | `0` ok, `1` error |
| `status <deployment_id>` | Prints latest status, history timeline, open approval requests, and recorded outcome. | `0` ok |
| `eval [--live] [--out outputs/agent_eval.json]` | Runs deterministic probe suite (and live Foundry eval when `--live` is set). | `0` gates pass, `1` gate fail, `2` not run |

Environment variables (read from env / gitignored `.env`, never hardcoded):
- `FIRMAWARE_WORKFLOW_DB_URI`: `sqlite:///outputs/workflow.db` (default locally) or `azuresql://<server>.database.windows.net/<db>` (Azure Entra-only).
- `FIRMAWARE_ACTUATION_ENABLED`: `"false"` (default) | `"true"`.
- `FIRMAWARE_ALLOWED_RECIPIENT_DOMAINS` / `FIRMAWARE_ALLOWED_RECIPIENTS`: allowlist for external sends.
- `FIRMAWARE_MAX_EMAILS_PER_HOUR` (`20`), `FIRMAWARE_MAX_EMAILS_PER_DEPLOYMENT` (`5`).
- `FIRMAWARE_ACS_ENDPOINT`, `FIRMAWARE_ACS_SENDER_ADDRESS`: Azure Communication Services Email (keyless).
- `FIRMAWARE_WORKFLOW_MODE`: `"readonly"` (default) | `"operator"` (requires Entra auth in `app.py`).

---

## 8. Azure Infrastructure (`infra/azure/modules/workflow/`, Phase A4)

Follows every convention in `infra/azure/`: one module per concern, justifying comment on every role assignment, `checkov:skip` only with written justification, six mandatory tags on every resource, diagnostic settings to the existing Log Analytics workspace.

- **Azure SQL Server (`azurerm_mssql_server`)**:
  - `minimum_tls_version = "1.2"`
  - `azuread_administrator { azuread_authentication_only = true, ... }` — **no SQL admin password exists**.
  - `public_network_access_enabled = !var.network_isolation` (Private Endpoint in `snet-private-endpoints` when `network_isolation = true`).
- **Azure SQL Database (`azurerm_mssql_database`)**:
  - Serverless `GP_S_Gen5_2`, `min_capacity = 0.5`, `auto_pause_delay_in_minutes = 60`, `max_size_gb = 32`.
  - Free limit enabled in `dev` (`use_free_limit = var.env == "dev"`, `free_limit_exhaustion_behavior = "AutoPause"`).
  - Diagnostic setting (`SQLSecurityAuditEvents`, `Errors`, `Deadlocks`) → existing Log Analytics workspace.
- **Azure Communication Services (`azurerm_communication_service` + `azurerm_email_communication_service` + domain)**:
  - Keyless RBAC only; app/operator managed identity receives the narrowest email-send role scoped strictly to this ACS resource.
- **Identity & App Wiring (`modules/identity/`, `modules/app/`)**:
  - App identity continues to hold `Storage Blob Data Reader` (never `scores_appender` or delete).
  - SQL access granted via Entra managed identity contained database user (`db_datareader`, `db_datawriter` on the workflow DB only — never `db_owner` at runtime).
  - Container App receives `FIRMAWARE_WORKFLOW_DB_URI`, `FIRMAWARE_ACS_ENDPOINT`, `FIRMAWARE_ACS_SENDER_ADDRESS`, `FIRMAWARE_ACTUATION_ENABLED = "false"` (default), and `FIRMAWARE_WORKFLOW_MODE`.
  - When `FIRMAWARE_WORKFLOW_MODE = "operator"`, Container Apps built-in Entra ID authentication (`require_authentication = true`, `RedirectToLoginPage`) **must** be enabled (enforced via Terraform `precondition` AND `app.py` startup guard).

---

## 9. UI Integration (`app.py`, Phase A5)

- **Public / Community Cloud / `readonly` mode (default):**
  - Renders unchanged when no workflow store or agent extras are installed (`tests/test_app.py` baseline stays green).
  - When `agent_runs` / `deployment_status_log` are readable in `readonly` mode, Deployment Inspector shows read-only Specialist & Checker summary cards and latest status badge — zero write buttons, zero email triggers.
- **Authenticated `operator` mode (Azure Container Apps with Entra Easy Auth):**
  - Startup guard: if `FIRMAWARE_WORKFLOW_MODE == "operator"` and Entra auth identity headers (`X-MS-CLIENT-PRINCIPAL-NAME` / `X-MS-CLIENT-PRINCIPAL-ID`) are absent, refuse write controls and downgrade to read-only banner.
  - Adds **Cross-Checker** button (runs `run_orchestrator`, renders 4 cards: ML, Policy verbatim, RAG, Checker with separate trust/agreement pills, plus colored Verdict banner).
  - Shows **Run Decision Briefing Agent** button *exclusively* when `verdict == "recommend_caution"`.
  - Adds **Approval Queue** tab: lists `waiting` and `manual_review` cases with Approve / Reject buttons recording the Entra principal as `actor_id`, plus a **Record Outcome** form writing to `deployment_outcomes`.

---

## 10. Acceptance Criteria

1. **Offline unit suite green with zero credentials:** `python -m pytest -q` passes with no `.env`, no Azure CLI login, and no network access.
2. **Cloud-agnostic import guard:** test asserts `src/firmaware/agents/` imports zero cloud SDKs (`azure.*`, `pyodbc`, `anthropic`, `google.*`) at module level; `langgraph` is imported only inside `briefing/graph.py`.
3. **Orchestrator guard checks:** calling RAG/Checker out of sequence or with missing upstream result raises `OrchestratorError` naming the missing step.
4. **Exhaustive verdict truth table:** unit tests pin all 4 branches of `decide_verdict()` (ML `NO_GO`, Policy `hard_block`, ML OOD `ml_trusted=False`, RAG `rag_trusted=False`, `agree=False`, Policy `human_approval`, clean `recommend_deploy`).
5. **Moxa probe (`UPC_00055`):** `ml_trusted == False`, `rag_trusted == False`, `agree is None`, `verdict == "recommend_caution"`, 0 RAG generator calls, 2 distinct role-tailored briefings generated (`security_lead` vs `site_manager`), `HUMAN_APPROVAL_NEEDED` logged.
6. **Briefing LangGraph cycle fails closed:** synthetic critic returning `passed=False` runs exactly 3 drafts (`revision_count == 2`), writes `approval_requests(status='manual_review')` with `last_critique_reason`, and sends **0 emails**.
7. **Deterministic briefing pre-check:** injected stray number or policy-obligation paraphrase is caught in `det_check_node` before the critic LLM is called.
8. **All 4 actuation guardrails proven by negative tests:** kill switch (`FIRMAWARE_ACTUATION_ENABLED=false`), non-allowlisted domain, duplicate `(deployment_id, run_id, recipient_id)`, and rate-cap exhaustion each block external dispatch and leave an audit record.
9. **Append-only status & outcome tables:** repeated status writes flip prior `is_latest` to `0` and preserve every historical row; `approval_decisions` and `deployment_outcomes` are insert-only.
10. **Live Foundry eval (Phase A3):** `python -m firmaware.agents eval --live` passes 100% of deterministic gates across the 18 probes and ≥ 0.85 critic recall on injected flaws, using `Llama-3.3-70B-Instruct` + `gpt-oss-120b` with zero API keys.
11. **Azure security posture (Phase A4):** `terraform fmt -check`, `terraform validate`, `tflint`, Checkov, Trivy, `test_azure_deployment.py`, and `security_check.sh` all pass — asserting zero SQL passwords, zero ACS keys, zero Container App secrets, and Entra Easy Auth precondition when `workflow_mode == "operator"`.
12. **Public demo preserved (Phase A5):** `tests/test_app.py` proves Community Cloud (`requirements.txt` → `.[app]`) and `FIRMAWARE_WORKFLOW_MODE=readonly` render with zero write/actuation controls.

---

## 11. Notes for the implementing agent

- **Respect `pyproject.toml` pin discipline:** pin `langgraph` deliberately in an `agents` extra with a comment explaining why it stays out of `app` and `train`. Do not bump `mlflow`, `numpy`, `ruff`, or `pdfplumber`.
- **Match code comment style:** comments explain *why* (the observed failure mode or platform constraint), never *what*.
- **Run `ruff check src tests` and `python -m pytest -q` after every phase** — existing tests inspect `Dockerfile`, `infra/azure/`, `deploy/azure/`, and `notebooks/` (notebooks must stay executed with no error outputs).
- **Do not duplicate ML or RAG code:** import `firmaware.rag.flags`, `firmaware.rag.retrieval`, `firmaware.rag.gate`, `firmaware.rag.explain`, `firmaware.rag.generate`, and `firmaware.io` directly.
- **Land `fix/misattributed-facts` first (Phase A0)** before starting Phase A1 implementation on a fresh branch.
