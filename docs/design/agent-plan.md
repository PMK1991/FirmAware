# FirmAware Agentic Workflow — Plan (Local + Azure)

> Phased plan for the judgment and human-approval workflow layer above FirmAware's ML and RAG layers. Target: **offline/local-first for development and CI, Azure-only for cloud deployment** (`infra/gcp` and `deploy/gcp` stay untouched).
> Companion to `docs/design/rag-plan.md` (evidence layer), `docs/design/azure-architecture.md` (ML layer), and `docs/design/agent-implementation-spec.md` (exact contracts, schema, IaC, and acceptance tests).
> Version 1.0 · 2026-12-25 · Prerequisite: the ML layer is deployed and `fix/misattributed-facts` (RAG writer grounding fixes) lands first.

---

## 0. Lessons carried from the FirmGuard lectures & videos (traceability)

Research inputs: FirmGuard Sessions 16–21 code, `.docx` guides, Gemini transcripts, and full review of Session 19's 75-minute recording.

| Practice / Observed Failure | Source | How FirmAware Carries or Upgrades It |
|---|---|---|
| An agent is defined by **the loop** (output of step *t* steers step *t+1*), not tool count or chat memory | S16 `FirmGuard_Agent_V1.docx`, `soloist.py` | Keep `src/firmaware/rag/` intact; introduce loops only where intermediate output genuinely steers the next step (bounded RAG refinement + Briefing critique/revise). |
| **Track A** (scale capability only when a gap is observed) vs **Track B** (scale infra only when load demands it) | S16 `FirmGuard_Agent_V1.docx` §4 | Start with structured per-step run traces in SQLite; defer queues, Redis, and multi-worker infrastructure until concurrency is real. |
| Split monolithic Soloist into focused **Specialists + Validator (Checker) + Orchestrator** | S17 `FirmGuard_Specialist_Stage_Overview.docx`, `checker.py` | Separate ML, Policy, RAG, and Checker so each is unit-testable and allows model tiering. **Upgrade (fixes FirmGuard A2):** Checker validates *both* ML (`unseen_categories` OOD) and RAG (`gate.assess` on raw hits). |
| Checker skips agreement (`agree = None`) when RAG has no real position; **verdict is plain Python** | S17 `checker.py`, `orchestrator.py` (Moxa `UPC_00055`) | Keep `decide_verdict()` 100% deterministic Python. Never collapse `insufficient_evidence` or `low_confidence` into a false "disagreement". |
| Defects are found by running on concrete probes (ML inventing test history; RAG borrowing inactive flags; Orchestrator inventing "1,300+ cases") | S17 `FirmGuard_Specialist_Stage_File_Guide.docx` | Carry FirmAware's **Provenance Before Prose** discipline: code owns numbers/flags/verbatim policies; deterministic grounding checks run before every critic/dispatch step. |
| Linear sequence (`ML → RAG → Checker`) does not earn a graph framework; guard checks are plain `if`s | S18 `orchestrator_langgraph.py` → S19 `orchestrator.py` | Assessment Orchestrator stays plain Python with named `OrchestratorError` guards. **LangGraph** is used *only* for the genuinely cyclic Decision Briefing loop (S19 exercise). |
| Production OT workflows are **~0.5–0.6 agentic**, never 100% autonomous: *"if a rule can do it, never use an agent"* | S19 recording (49:40–53:10), `agent db design.docx` | Routing, site/recipient lookup, policy matching, trust math, verdict rules, status logging, and actuation guardrails stay deterministic Python. |
| **Decision Briefing Agent** (Evaluator–Optimizer): role-tailored prioritization → draft → cross-model critique (max 2 revisions) → fail closed to `manual_review` | S19 recording (31:00–46:00), `briefing/*.py`, `Deployment 55 walk through.docx` | Fires **only** on `recommend_caution`. Cross-model critique reuses Foundry's two deployed families (`Llama-3.3-70B` writer + `gpt-oss-120b` critic, or Claude fallback). |
| 4-table human workflow schema + gaps **A10, A17, A20** (Oracle wallet, SendGrid API key, unguarded `send_email`, missing outcome truth) | S19 `agent db design.docx`, S20 `sendgrid_config.docx`, `FirmGuard_System_Design_HLD_LLD.md` | Replace Oracle + SendGrid with **keyless Azure SQL Serverless (Entra-only) + Azure Communication Services Email (Managed Identity)**. Add 4 actuation guardrails + `agent_runs` + `deployment_outcomes`. |
| Separate prompts from code for versioning; Dev/Staging/Prod isolation | S21 `Notes by Gemini.docx` | Centralize agent prompts with deterministic version hash stamped into every `agent_runs` row. |

---

## 1. Decisions locked

| Decision | Choice | Consequence |
|---|---|---|
| Agent role boundary | Bounded agentic workflow (~0.5–0.6 agentic): **code owns rails, data contracts, verdicts, and lookups; agents own cross-signal judgment, optional thin-evidence query refinement, and role-tailored briefing/critique** | Physical deploy approval remains strictly human. Zero LLM calls are spent on routing, policy math, or verdict computation. |
| Orchestration split | **Plain Python** for the linear Assessment Orchestrator (`ML → Policy → RAG → Checker → Verdict`); **LangGraph (`StateGraph`)** strictly for the cyclic Decision Briefing loop (`prioritize → draft → det_check → critique → revise`), isolated behind an optional `agents` extra in `pyproject.toml` | Satisfies the S19 LangGraph pattern where a cycle actually exists, while keeping `.[app]` and `.[train]` images free of `langgraph`. |
| RAG Specialist loop | Reuse FirmAware's 6-route `firmaware.rag.retrieval` in 1 pass, plus an **optional 1-hop query-refinement loop** *only* when an in-corpus vendor lands `low_confidence` | Preserves FirmAware's deterministic 6-route coverage while enabling genuine recovery on thin covered-vendor queries. Out-of-corpus vendors (Moxa) still refuse at hop 0 with **zero** LLM calls. |
| Policy Specialist | Built in Phase A1 as a **deterministic** specialist over FirmAware's verbatim `Policy` chunks (rule + Exception Process) | Completes what FirmGuard paused; eliminates LLM policy-paraphrase risk by construction. |
| Structured LLM interface | Shared `generate_structured()` JSON-envelope + schema validator + 1 repair retry over `firmaware.rag.generate.Generator` | Works identically on Foundry `Llama-3.3-70B-Instruct` (which has `Tool calling: No, Response formats: Text` and returns HTTP 422 on `response_format`) and on Claude / GPT models. |
| Workflow state store | **SQLite** locally (and in CI) + **Azure SQL Database Serverless Free Tier** (`azuread_authentication_only = true`, Managed Identity) on Azure, behind a shared `WorkflowStore` protocol | Zero keys or Oracle wallets; $0/mo dev DB floor; preserves relational `UNIQUE`/`FOREIGN KEY`/`CHECK` guarantees across all 6 tables. |
| Outbound email | **Simulated file sink** locally/by default + **Azure Communication Services (ACS) Email** via `DefaultAzureCredential` on Azure, behind 4 mandatory actuation guardrails | Eliminates SendGrid API keys; `FIRMAWARE_ACTUATION_ENABLED=false` by default prevents accidental external emails. |
| UI write boundary | Public/demo `app.py` stays **strictly read-only** (`FIRMAWARE_WORKFLOW_MODE=readonly`). Briefing dispatch, Approve/Reject, and Outcome write-back are enabled **only** behind Entra ID authentication (or via CLI) | Protects the public demo (`firmaware.streamlit.app`) and current unauthenticated dev page invariants while enabling real operator workflows in Azure. |

---

## 2. What changes versus FirmGuard's prototype

Four structural upgrades over FirmGuard S19–S20 so FirmAware never inherits the lecture's known defects:

1. **Symmetric Checker (closes FirmGuard A2 & A4).** FirmGuard's Checker audited RAG trust but accepted ML at face value, even though Moxa silently scored as Cisco. FirmAware's `model.py` already emits `unseen_categories` per row, so the Checker audits **both** `ml_trusted` (no unseen vendor/device OOD) and `rag_trusted` (independent re-run of `rag.gate.assess` on raw hits).
2. **Advisory verdict vocabulary (`recommend_*`) + Policy gate.** Verdicts are named `recommend_block`, `recommend_caution`, and `recommend_deploy` — making human authority explicit in the data contract. Blocking policies map to `recommend_block`; approval-requiring policies map to `recommend_caution`.
3. **Dual-gate briefing critique + actuation guardrails (closes FirmGuard A20).** Before paying for a cross-model critic LLM call, a deterministic pre-check catches stray numbers, policy paraphrases, missing deployment IDs, or length violations. Before any email leaves the system, four hard guardrails run: kill switch, recipient allowlist, idempotency key, and rate cap.
4. **Six-table state spine closing the outcome loop (closes FirmGuard A5).** Adds `agent_runs` (structured trace + prompt/model/index version) and `deployment_outcomes` (append-only post-deployment truth) alongside FirmGuard's 4 approval tables.

---

## 3. Repository placement

Carries FirmAware's cloud-agnostic rule: nothing in `src/firmaware/agents/` imports an Azure or cloud SDK at module level.

```text
src/firmaware/agents/
  __init__.py
  __main__.py                  CLI: assess | brief | decide | outcome | status | eval
  contracts.py                 Typed dataclasses + OrchestratorError
  structured.py                JSON-envelope structured generation over Generator
  prompts.py                   Versioned prompt templates + PROMPT_VERSION hash
  specialists/
    ml.py                      Reads scored row + unseen_categories + active flags
    policy.py                  Deterministic policy matcher (verbatim rules + triggers)
    rag.py                     Wraps firmaware.rag (6 routes + optional 1-hop refine)
  checker.py                   Symmetric ML + RAG trust check + agreement judgment
  orchestrator.py              Plain-Python sequence + 2 guard checks + decide_verdict()
  briefing/
    prioritizer.py             Role-ranked facts + explicit gap_note
    drafter.py                 3-4 sentence plain-language email draft
    critique.py                Deterministic pre-check + cross-model 4-rule critic
    graph.py                   LangGraph StateGraph cyclic draft <-> critique loop
    dispatch.py                4 actuation guardrails + SimulatedSink | AzureEmailSink
  store.py                     WorkflowStore protocol: SQLiteStore + lazy AzureSQLStore
  evaluate.py                  Deterministic + live Foundry agent evaluation harness

infra/azure/modules/workflow/  Azure SQL Serverless (Entra-only), ACS Email, RBAC
deploy/azure/                  workflow smoke test + security assertions
tests/
  test_agents_orchestrator.py  Guard checks, verdict truth table, Moxa/OOD, Policy
  test_agents_briefing.py      LangGraph cycle, 2-retry manual_review, guardrails, SQLite
  test_agents_eval.py          Offline probe suite & structured envelope parser tests
```

---

## 4. Phases

Each phase is independently testable, reviewable, and shippable.

### A0 — Prerequisite: Land RAG Writer Grounding Baseline
Finish and merge `fix/misattributed-facts` so `src/firmaware/rag/generate.py`, `explain.py`, and `evaluate.py` are stable on `main`.
**Done when:** `ruff check src tests` and `python -m pytest -q` pass on `main` with baseline `outputs/rag_eval.json` recorded.

### A1 — Offline Assessment Orchestrator *(zero cloud spend)*
Build `contracts.py`, `structured.py`, `prompts.py`, `specialists/{ml,policy,rag}.py`, `checker.py`, `orchestrator.py`, and `python -m firmaware.agents assess <deployment_id>`.
- Linear plain-Python pipeline: `ML Specialist → Policy Specialist → RAG Specialist → Checker → decide_verdict() → summary`.
- Two explicit guard checks (`OrchestratorError`) before RAG and before Checker.
- Symmetric Checker: re-derives `rag_trusted` independently on raw hits, checks `ml_trusted` via `unseen_categories`, skips agreement (`agree = None`) on `insufficient_evidence` / `low_confidence` / `no_flag_evidence`, records `independent_corroboration = False` when only `internal_derived` docs exist.
- Optional 1-hop RAG query refinement fires *only* when an in-corpus vendor lands `low_confidence`.
**Done when:** offline unit tests pass with a fake `Generator` covering all verdict paths, guard-check failures, Moxa (`UPC_00055` → `recommend_caution`, `ml_trusted=False`, `rag_trusted=False`, `agree=None`, 0 RAG LLM calls), and `UPC_00051/00052/00053` probes.

### A2 — Decision Briefing Agent & Local SQLite Workflow Store *(zero cloud spend)*
Add `agents` optional extra (`langgraph` pinned) in `pyproject.toml`. Build `briefing/{prioritizer,drafter,critique,graph,dispatch}.py`, `store.py` (`SQLiteStore`), and CLI commands `brief`, `seed-recipients`, `decide`, `outcome`, `status`.
- Trigger discipline: `brief` skips immediately unless `verdict == "recommend_caution"`.
- LangGraph `StateGraph` runs `prioritize → draft → det_check → critique → (revise | dispatch | manual_review)` with `max_revisions = 2`.
- Dual-gate critique: free deterministic pre-check followed by cross-model 4-rule audit.
- Fail closed: 3rd failure writes `approval_requests(status='manual_review')` and sends **0 emails**.
- All 4 actuation guardrails active; local default writes to `outputs/simulated_emails/`.
**Done when:** Moxa (`UPC_00055`) end-to-end local run produces 2 distinct role-tailored briefings (`security_lead` vs `site_manager`), persists all 6 tables cleanly in SQLite, forced-failure test proves 2 retries → `manual_review` with 0 emails sent, and kill-switch/allowlist/idempotency/rate-cap tests all pass.

### A3 — Evaluation Harness & Cross-Model Live Calibration
Build `evaluate.py` and `python -m firmaware.agents eval`.
- Fixed 18-probe suite (mirroring `rag eval-generation`): highest/lowest risk per vendor, `no_flag_evidence`, policy-triggered rows, real Moxa (`UPC_00055`), synthetic out-of-corpus vendor, plus synthetic flawed-draft unit probes for the critic.
- Live run against Foundry: `Llama-3.3-70B-Instruct` as drafter/specialist + `gpt-oss-120b` as cross-model critic (or Claude fallback).
**Done when:** deterministic gates are 100% (verdicts, guard checks, Moxa refusal, 0 stray numbers in briefings, 0 policy paraphrases, guardrails), critic recall on injected flaws ≥ 0.85, and baseline latency/token report is saved.

### A4 — Azure Workflow Infrastructure & Keyless Actuation
Terraform `infra/azure/modules/workflow/`:
- **Azure SQL Server + Serverless Database (Free Tier)** with `azuread_authentication_only = true` (zero SQL passwords), auto-pause enabled, diagnostic logs to Log Analytics.
- **Azure Communication Services + Email Communication Service** (Azure-managed domain in dev, custom domain optional in prod), keyless Entra RBAC (`Communication and Email Service Owner` or scoped custom/built-in email send role on the ACS resource only).
- Lazy `AzureSQLStore` (via `pyodbc`/`mssql-python` + Entra token) and `AzureEmailSink` (via `azure-communication-email` + `DefaultAzureCredential`) behind the `azure` extra.
- Extend `tests/test_azure_deployment.py` and `deploy/azure/security_check.sh` to pin zero SQL passwords, zero ACS keys, kill-switch default `false`, and least-privilege RBAC.
**Done when:** `terraform fmt/validate`, `tflint`, Checkov, Trivy, and `pytest` pass; dev deploy verifies keyless DB writes and one real email to an allowlisted test address when `FIRMAWARE_ACTUATION_ENABLED=true`.

### A5 — Entra-Authenticated Operator UI & Outcome Write-Back
Extend `app.py` and `infra/azure/modules/app/` while preserving the public read-only demo:
- `FIRMAWARE_WORKFLOW_MODE=readonly` (default for Community Cloud and public dev): Deployment Inspector can display read-only Specialist / Checker / Status panels if a store is configured, with **zero** write buttons.
- `FIRMAWARE_WORKFLOW_MODE=operator` (only valid when Azure Container Apps Entra ID Easy Auth is enabled — enforced at startup by failing closed if Entra headers/config are absent): unlocks "Run Assessment", "Run Decision Briefing" (shown *only* on `recommend_caution`), "Approve / Reject" decision buttons (recording the authenticated Entra user as `actor_id`), and "Record Post-Deployment Outcome".
**Done when:** `tests/test_app.py` proves public/demo mode remains strictly read-only, unauthenticated write requests fail closed, and an end-to-end operator approval + outcome record is verified in `dev`.

---

## 5. Sequencing and cost estimate

- **Phases A1–A2:** **$0 cloud cost** — 100% local/offline testable with SQLite, simulated email files, and fake `Generator`.
- **Phase A3:** Pay-per-token Foundry inference only (~$0.01–$0.02 per full 18-probe eval run; ≤5 LLM calls for `deploy`/`block`, ≤11 calls for `caution` with 2 recipients).
- **Phase A4–A5 (dev):**
  - Azure SQL Serverless Free Tier: **$0/month** (within 100k vCore-seconds/mo and 32 GB lifetime free offer, auto-pause 60 min).
  - Azure Communication Services Email: **pay-as-you-go**, ~$0.00025/email (effectively $0/month at dev/OT volumes).
  - Container Apps: unchanged (`min_replicas = 0` in dev).
- **Prod note:** Azure SQL Serverless transitions off Free Tier if workload exceeds limits; private endpoints for SQL and ACS should follow `var.network_isolation = true` alongside storage and Foundry.

---

## 6. Deferred / explicitly out of scope (v1)

- **Email reply / interactive Approve buttons inside email clients:** Automation convenience, not core agent logic (S20 note); approvals happen via authenticated UI or CLI.
- **Cross-vendor dependency graph (`deployment_dependencies.csv`):** Lies outside FirmAware's 27-column scoring contract; remains an open future enhancement.
- **Free-form multi-turn chat over the database:** Keep investigations structured per deployment until single-deployment assessment and briefing pass all A3 gates.
- **Automated retraining triggered by `deployment_outcomes`:** Outcome capture begins in A2/A5; training remains a deliberate manual/dispatched act per `docs/design/azure-architecture.md`.
