# FirmAware

Firmware deployment-risk decision support: an ML risk model, a RAG evidence
layer over historical deployment documents, and a human-in-the-loop agentic
approval workflow, deployed keylessly on Azure and GCP.

## Problem statement

Firmware deployment failures make devices unavailable, force rollbacks, or
degrade a site after rollout. Release teams need a repeatable risk signal
**before** they approve a deployment, and that signal has three hard
constraints:

1. **No leakage.** It must not learn from post-deployment facts
   (`time_to_failure_hours`, `rollback_required`), identifiers, or the future.
2. **No silent drift.** Unseen vendors, devices, or versions must be flagged,
   not quietly mapped onto a known category.
3. **No unearned trust.** A probability alone is not a decision. The operator
   needs to see *why* a deployment is risky, grounded in historical evidence
   and policy, with a person approving anything that leaves the system.

FirmAware turns historical deployment outcomes into a `GO` / `NO_GO` decision
with `LOW` / `MEDIUM` / `HIGH` risk bands. The decision threshold minimises
business cost rather than maximising accuracy, because a missed risky
deployment costs five times as much as a false alarm:

```text
expected_cost = 5 × false_negatives + false_positives
```

The model output is treated as an early-warning signal. Retrieved evidence,
verbatim policy, and an operator approval sit on top of it before anything
is actioned.

## High-level architecture

```mermaid
flowchart TB
    subgraph ML["Layer 1: ML risk model"]
        H["Deployment history"] --> V["Schema contract"] --> F["Feature derivation"]
        F --> CV["Chronological CV + tuning"]
        CV --> C["Cost-optimal champion + threshold"]
        C --> REG["MLflow registry: raw-input PyFunc"]
        U["Upcoming deployments"] --> REG --> S[("Append-only scores + OOD flags")]
    end

    subgraph RAG["Layer 2: RAG evidence"]
        CORP[("Corpus: postmortems, advisories, runbooks, policies, matrices")] --> IDX["Azure AI Search"]
        IDX --> ROUTE["6-route retrieval + evidence gate"]
        ROUTE --> GEN["Grounded explanation (Llama-3.3-70B on Foundry)"]
    end

    subgraph AG["Layer 3: Agentic workflow"]
        ORCH["Assessment orchestrator (ML -> Policy -> RAG -> Checker)"] --> VER{"Deterministic verdict"}
        VER -->|recommend_caution| BRIEF["LangGraph briefing agent (draft -> check -> critique -> revise)"]
        BRIEF --> APPR["Human approval queue"]
        APPR --> ACT["Guarded actuation (kill switch, allowlist, rate caps)"]
    end

    S --> ORCH
    GEN --> ORCH
    ACT --> SQL[("Azure SQL: workflow store")]
    ACT --> MAIL["ACS Email"]
    UI["Streamlit operator page (Entra ID sign-in)"] --- S
    UI --- APPR
```

| Layer | What it does | Key design choices |
|---|---|---|
| **ML risk model** | Validates a 30-column contract, derives features, tunes logistic regression and XGBoost with expanding-window chronological CV, and publishes the lowest-cost champion with its threshold baked into one raw-input MLflow PyFunc. | One preprocessing path shared by training, batch, and online scoring. Leakage fields dropped before training. Unseen categories reported per row. Scores are append-only. |
| **RAG evidence** | Routes each deployment through six retrieval routes (evidence, transition, runbook, cross-vendor, policy, matrix), gates the result, and writes a grounded explanation. | Out-of-corpus vendors are refused with zero LLM calls. Deployment facts are rendered by code, not the model. Policies are shown verbatim. Prose with stray numbers or obligation language is withheld. |
| **Agentic workflow** | A plain-Python orchestrator (ML, Policy, and RAG specialists, then a symmetric Checker) yields `recommend_block`, `recommend_caution`, or `recommend_deploy`. Caution cases go to a bounded LangGraph agent that drafts role-specific briefings and has them critiqued by a second model. | Verdicts are decided by deterministic rules, never by an LLM. At most 2 revisions before failing closed to manual review. Human approval required. External email is off by default. |

**Deployment.** Both clouds run keyless: GitHub OIDC federation, managed
identities, digest-pinned images, and no stored secrets. On **Azure**, an
Azure ML pipeline gates model registration, managed batch and online endpoints
serve the model (blue/green), and Container Apps hosts the operator page behind
Entra ID sign-in. Workflow state lives in Entra-only Azure SQL Serverless and
notifications go through keyless ACS Email. On **GCP**, Cloud Run Jobs run
nightly from Cloud Scheduler against GCS. Every merge to `main` passes CI gates
(ruff, pytest, Terraform validate/tflint, Checkov, tfsec, Gitleaks, ShellCheck,
Trivy) and an 8-control post-deploy security check.

## Evaluation results

| Layer | Benchmark | Result | Gate |
|---|---|---|---|
| **ML risk model** | Chronological holdout: 4,013 future rows, 5:1 FN:FP cost | XGBoost champion at threshold `0.19`: expected cost **2,122** (logistic regression: 2,281), recall **99.3%**, ROC-AUC **0.724** | Pass |
| **RAG retrieval** | 164 gold citation queries, 55 upcoming deployments, 3 negative controls | Evidence Recall@5 **89.3%**, MRR **0.627**, negative controls **3/3** with 0 LLM calls | Pass (5/5) |
| **RAG generation** | 18 fixed probes, Llama-3.3-70B writer with gpt-oss-120b judge | Claim precision **94.5%**, numbers **100%**, flags **100%**, refusals **100%** | Pass |
| **Agents (offline)** | 18 probes plus guard, truth-table, guardrail, and pre-check suites | Verdict rules, OOD refusal, policy scope, and guardrails all **100%**, with 0 LLM calls | Pass (8/8) |
| **Agents (live Foundry)** | 18 probes, LangGraph briefing, 10-case cross-model critic | Critic flaw recall **100% (8/8)**, clean-control pass rate **100% (2/2)** | Pass (10/10) |
| **Engineering** | Full test suite, CI security gates, live Azure dev deploy | All tests pass, 7/7 CI gates pass, 8/8 post-deploy security controls pass | Pass |

### ML: holdout comparison

| Metric | XGBoost (champion) | Logistic regression |
|---|---:|---:|
| Decision threshold | 0.19 | 0.30 |
| Expected cost (5×FN + FP) | **2,122** | 2,281 |
| Recall | **99.30%** | 94.99% |
| False negatives | **13** | 93 |
| ROC-AUC | **0.7238** | 0.7196 |
| PR-AUC | **0.7045** | 0.7036 |
| Brier score | **0.2098** | 0.2123 |
| Precision | 47.27% | **49.27%** |
| False positive rate | 95.41% | **84.23%** |

The 5:1 cost ratio pushes the threshold down: only 13 of 1,857 risky
deployments are missed, but the false positive rate is 95%. That is why the
model is treated as an early warning and the RAG and agent layers sit on top
of it. Of 55 upcoming deployments, 1 was flagged out-of-distribution
(`UPC_00055`, vendor Moxa) instead of being scored as if it were a known
vendor.

### RAG: retrieval by route

| Route | Result |
|---|---|
| Evidence (overall) | Recall@5 **89.25%**: Advisory 100%, RiskNote 87.5%, Postmortem 78.8% |
| Transition / Runbook | Cited hit **100%** each |
| Cross-vendor | Cited hit **63.2%**, applied 82.6% |
| Negative controls | **3/3** refused (out-of-corpus vendor, synthetic vendor, ungrounded flag), 0 LLM calls |

### Agents: what live evaluation caught

Running against live Foundry models surfaced four defects that unit tests with
scripted fakes could not, and all four are fixed. The largest: orchestrator
summaries withheld by the grounding gate dropped from **18/18 to 4/18** once
the summary prompt stopped asking the model to restate policy. Critic
specificity on clean drafts rose from **50% to 100%** after its prompt was
aligned with the drafter's policy-omission rule.

### Known gaps

- The ML model is uncalibrated (FPR 95%). Recalibrate once real outcomes are
  recorded through the approval workflow.
- All corpus documents are derived from the same history the model trained on,
  so the Checker reports no independent corroboration. External advisories
  would change that.
- 4 of 18 live orchestrator summaries are still withheld for benign wording.
- The 16-probe generation set cannot detect differences of 1 to 3 points
  between writer models. Comparisons need at least 50 paired probes.
