"""CLI entry point for FirmAware's Agentic Workflow (`python -m firmaware.agents`)."""

from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path

import pandas as pd
import yaml

from ..rag.__main__ import (
    DEFAULT_CORPUS,
    DEFAULT_SCORES,
    DEFAULT_UPCOMING,
    NOT_RUN,
    _backend,
    _generator,
    _load_env,
    _missing,
)
from ..rag.corpus import load_manifest
from ..rag.generate import judge_from_env
from .briefing import (
    email_backend_from_env,
    guardrail_config_from_env,
    run_briefing_agent,
)
from .evaluate import evaluate_agents
from .orchestrator import run_orchestrator
from .store import WorkflowStore, store_from_uri

DEFAULT_METADATA = Path("demo") / "artifacts" / "metadata.json"
DEFAULT_SIMULATED_EMAIL_DIR = Path("outputs") / "simulated_emails"
DEFAULT_EVAL_REPORT = Path("outputs") / "agent_eval.json"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m firmaware.agents")
    commands = parser.add_subparsers(dest="command", required=True)

    assess_cmd = commands.add_parser(
        "assess",
        help="run ML, Policy, RAG, Checker, and deterministic verdict for one deployment",
    )
    assess_cmd.add_argument("deployment_id")
    assess_cmd.add_argument("--corpus", type=Path, default=DEFAULT_CORPUS)
    assess_cmd.add_argument("--upcoming", type=Path, default=DEFAULT_UPCOMING)
    assess_cmd.add_argument("--scores", type=Path, default=DEFAULT_SCORES)
    assess_cmd.add_argument("--metadata", type=Path, default=DEFAULT_METADATA)
    assess_cmd.add_argument("--db", default=None, help="workflow DB URI (default SQLite)")
    assess_cmd.add_argument("--no-store", action="store_true", help="skip persisting run & status")
    assess_cmd.add_argument("--no-generate", action="store_true", help="run deterministic checks only")
    assess_cmd.add_argument("--no-refine", action="store_true", help="disable 1-hop RAG refinement")
    assess_cmd.add_argument("--out", type=Path, help="optional JSON path for the full assessment")

    brief_cmd = commands.add_parser(
        "brief",
        help="assess and run the Decision Briefing Agent (activates only on recommend_caution)",
    )
    brief_cmd.add_argument("deployment_id")
    brief_cmd.add_argument("--corpus", type=Path, default=DEFAULT_CORPUS)
    brief_cmd.add_argument("--upcoming", type=Path, default=DEFAULT_UPCOMING)
    brief_cmd.add_argument("--scores", type=Path, default=DEFAULT_SCORES)
    brief_cmd.add_argument("--metadata", type=Path, default=DEFAULT_METADATA)
    brief_cmd.add_argument("--db", default=None, help="workflow DB URI (default SQLite)")
    brief_cmd.add_argument("--no-refine", action="store_true", help="disable 1-hop RAG refinement")
    brief_cmd.add_argument(
        "--email-dir",
        type=Path,
        default=DEFAULT_SIMULATED_EMAIL_DIR,
        help="directory for simulated email files",
    )
    brief_cmd.add_argument(
        "--send-live",
        action="store_true",
        help="use keyless Azure Communication Services Email when configured (still gated by guardrails)",
    )
    brief_cmd.add_argument("--out", type=Path, help="optional JSON path for the briefing result")

    seed_cmd = commands.add_parser(
        "seed-recipients",
        help="idempotently upsert notification_recipients from a CSV or YAML file",
    )
    seed_cmd.add_argument("--file", type=Path, required=True)
    seed_cmd.add_argument("--db", default=None, help="workflow DB URI (default SQLite)")

    decide_cmd = commands.add_parser(
        "decide",
        help="record a human APPROVED or REJECTED decision for an approval request",
    )
    decide_cmd.add_argument("request_id", type=int)
    decide_cmd.add_argument("--decision", choices=("approved", "rejected"), required=True)
    decide_cmd.add_argument("--actor", required=True, help="approver identity (UPN or operator id)")
    decide_cmd.add_argument("--notes", default=None)
    decide_cmd.add_argument("--db", default=None, help="workflow DB URI (default SQLite)")

    outcome_cmd = commands.add_parser(
        "outcome",
        help="append a post-deployment physical outcome for a deployment",
    )
    outcome_cmd.add_argument("deployment_id")
    outcome_cmd.add_argument(
        "--actual",
        choices=("SUCCESS", "DEGRADED", "ROLLBACK", "FAILED"),
        required=True,
    )
    outcome_cmd.add_argument("--actor", required=True, help="operator recording the outcome")
    outcome_cmd.add_argument("--ttf-hours", type=float, default=None)
    outcome_cmd.add_argument("--rollback-required", action="store_true", default=False)
    outcome_cmd.add_argument("--notes", default=None)
    outcome_cmd.add_argument("--db", default=None, help="workflow DB URI (default SQLite)")

    status_cmd = commands.add_parser(
        "status",
        help="inspect latest workflow status, history, approval requests, and outcomes",
    )
    status_cmd.add_argument("deployment_id")
    status_cmd.add_argument("--db", default=None, help="workflow DB URI (default SQLite)")

    eval_cmd = commands.add_parser(
        "eval",
        help="run the fixed-probe agentic evaluation suite (offline by default, or --live with Foundry/Claude)",
    )
    eval_cmd.add_argument("--corpus", type=Path, default=DEFAULT_CORPUS)
    eval_cmd.add_argument("--upcoming", type=Path, default=DEFAULT_UPCOMING)
    eval_cmd.add_argument("--scores", type=Path, default=DEFAULT_SCORES)
    eval_cmd.add_argument("--metadata", type=Path, default=DEFAULT_METADATA)
    eval_cmd.add_argument("--live", action="store_true", help="run with real writer & cross-model critic")
    eval_cmd.add_argument("--no-refine", action="store_true", help="disable 1-hop RAG refinement")
    eval_cmd.add_argument("--out", type=Path, default=DEFAULT_EVAL_REPORT)
    return parser


def _load_threshold(metadata_path: Path) -> float | None:
    if not metadata_path.exists():
        return None
    data = json.loads(metadata_path.read_text(encoding="utf-8"))
    raw = data.get("threshold")
    return float(raw) if raw is not None else None


def _verdict_to_status(verdict: str) -> str:
    if verdict == "recommend_deploy":
        return "GO"
    if verdict == "recommend_block":
        return "NO_GO"
    return "HUMAN_APPROVAL_NEEDED"


def _persist_assessment(store: WorkflowStore, result) -> str:
    store.record_agent_run(result)
    return store.write_deployment_status(
        result.deployment_id,
        _verdict_to_status(result.verdict),  # type: ignore[arg-type]
        ml_score=result.ml.probability,
        run_id=result.run_id,
    )


def _cmd_assess(args: argparse.Namespace) -> int:
    _load_env()
    reason = _missing(args.corpus / "manifest.json", args.upcoming, args.scores)
    if reason:
        print(f"[agents] not run: {reason}")
        return NOT_RUN

    records = load_manifest(args.corpus)["documents"]
    backend = _backend(args.corpus)
    generator = None if args.no_generate else _generator()
    upcoming_df = pd.read_csv(args.upcoming)
    scores_df = pd.read_csv(args.scores)
    threshold = _load_threshold(args.metadata)

    result = run_orchestrator(
        args.deployment_id,
        upcoming_df=upcoming_df,
        scores_df=scores_df,
        records=records,
        backend=backend,
        generator=generator,
        threshold=threshold,
        enable_refinement=not args.no_refine,
    )

    if not args.no_store:
        store = store_from_uri(args.db)
        label = _persist_assessment(store, result)
        print(f"[agents] persisted status_label={label}")

    print(f"[agents] run_id={result.run_id} prompt_version={result.prompt_version}")
    print(f"[agents] deployment={result.deployment_id} verdict={result.verdict.upper()}")
    for item in result.verdict_reasons:
        print(f"[agents]   reason: {item}")
    print("[agents] deployment facts:")
    print(result.ml.context_block)
    print(
        f"[agents] checker ml_trusted={result.checker.ml_trusted} "
        f"rag_trusted={result.checker.rag_trusted} agree={result.checker.agree}"
    )
    print(f"[agents]   agreement: {result.checker.agreement_reason}")
    if result.policy.matches:
        print(f"[agents] matched policies ({len(result.policy.matches)}):")
        for match in result.policy.matches:
            print(f"  - {match.doc_id} [{match.severity}] ({', '.join(match.matched_flags)})")
    if result.summary:
        print(f"[agents] summary ({result.summary_generated_by}):")
        print(result.summary)
    elif result.summary_withheld:
        print(f"[agents] summary withheld: {result.summary_withheld}")

    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(result.to_dict(), indent=2), encoding="utf-8")
        print(f"[agents] wrote {args.out}")
    return 0


def _cmd_brief(args: argparse.Namespace) -> int:
    _load_env()
    reason = _missing(args.corpus / "manifest.json", args.upcoming, args.scores)
    if reason:
        print(f"[agents] not run: {reason}")
        return NOT_RUN

    writer = _generator()
    if writer is None:
        print("[agents] not run: no generator configured in .env (Foundry or Anthropic)")
        return NOT_RUN
    critic = judge_from_env() or writer

    records = load_manifest(args.corpus)["documents"]
    backend = _backend(args.corpus)
    upcoming_df = pd.read_csv(args.upcoming)
    scores_df = pd.read_csv(args.scores)
    threshold = _load_threshold(args.metadata)

    assessment = run_orchestrator(
        args.deployment_id,
        upcoming_df=upcoming_df,
        scores_df=scores_df,
        records=records,
        backend=backend,
        generator=writer,
        threshold=threshold,
        enable_refinement=not args.no_refine,
    )
    store = store_from_uri(args.db)
    if assessment.verdict != "recommend_caution":
        _persist_assessment(store, assessment)

    briefing = run_briefing_agent(
        orchestrator_result=assessment,
        store=store,
        writer_generator=writer,
        critic_generator=critic,
        email_backend=email_backend_from_env(
            simulated_dir=args.email_dir, use_simulated=not args.send_live
        ),
        guardrail_config=guardrail_config_from_env(),
    )
    print(
        f"[agents] briefing status={briefing.status} verdict={briefing.verdict} "
        f"run_id={briefing.run_id}"
    )
    if briefing.reason:
        print(f"[agents]   {briefing.reason}")
    for rec in briefing.recipients:
        print(
            f"[agents]   recipient={rec.email} role={rec.role} outcome={rec.outcome} "
            f"revisions={rec.revision_count} detail={rec.dispatch_detail or rec.last_critique_reason or '-'}"
        )
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(briefing.to_dict(), indent=2), encoding="utf-8")
        print(f"[agents] wrote {args.out}")
    return 0


def _cmd_seed_recipients(args: argparse.Namespace) -> int:
    _load_env()
    if not args.file.exists():
        print(f"[agents] recipient file not found: {args.file}")
        return 1
    rows: list[dict]
    if args.file.suffix.lower() in {".yaml", ".yml"}:
        loaded = yaml.safe_load(args.file.read_text(encoding="utf-8"))
        rows = loaded.get("recipients", loaded) if isinstance(loaded, dict) else loaded
    else:
        with args.file.open(encoding="utf-8", newline="") as handle:
            rows = list(csv.DictReader(handle))

    store = store_from_uri(args.db)
    for row in rows:
        rec = store.upsert_recipient(
            site_id=row["site_id"],
            role=row["role"],
            email=row["email"],
            approval_type=row.get("approval_type") or "recommend_caution",
            tracking_label=row.get("tracking_label") or None,
        )
        print(f"[agents] seeded recipient_id={rec.recipient_id} {rec.site_id} {rec.role} -> {rec.email}")
    return 0


def _cmd_decide(args: argparse.Namespace) -> int:
    _load_env()
    store = store_from_uri(args.db)
    decision_id, label = store.record_decision(
        request_id=args.request_id,
        decision=args.decision,
        actor_id=args.actor,
        notes=args.notes,
    )
    print(f"[agents] recorded decision_id={decision_id} decision={args.decision} label={label}")
    return 0


def _cmd_outcome(args: argparse.Namespace) -> int:
    _load_env()
    store = store_from_uri(args.db)
    outcome_id = store.record_outcome(
        deployment_id=args.deployment_id,
        actual_outcome=args.actual,
        recorded_by=args.actor,
        time_to_failure_hours=args.ttf_hours,
        rollback_required=args.rollback_required,
        notes=args.notes,
    )
    print(f"[agents] recorded outcome_id={outcome_id} deployment={args.deployment_id} actual={args.actual}")
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    _load_env()
    store = store_from_uri(args.db)
    latest = store.get_latest_status(args.deployment_id)
    history = store.get_status_history(args.deployment_id)
    requests = store.list_approval_requests(deployment_id=args.deployment_id)
    outcomes = store.get_outcomes(args.deployment_id)
    payload = {
        "deployment_id": args.deployment_id,
        "latest_status": latest,
        "status_history": history,
        "approval_requests": requests,
        "outcomes": outcomes,
    }
    print(json.dumps(payload, indent=2))
    return 0


def _cmd_eval(args: argparse.Namespace) -> int:
    _load_env()
    reason = _missing(args.corpus / "manifest.json", args.upcoming, args.scores)
    if reason:
        print(f"[agents] eval not run: {reason}")
        return NOT_RUN

    writer = None
    critic = None
    if args.live:
        writer = _generator()
        if writer is None:
            print("[agents] eval --live not run: no generator configured in .env (Foundry or Anthropic)")
            return NOT_RUN
        critic = judge_from_env() or writer

    records = load_manifest(args.corpus)["documents"]
    backend = _backend(args.corpus)
    upcoming_df = pd.read_csv(args.upcoming)
    scores_df = pd.read_csv(args.scores)
    threshold = _load_threshold(args.metadata)

    report = evaluate_agents(
        records=records,
        backend=backend,
        upcoming_df=upcoming_df,
        scores_df=scores_df,
        writer=writer,
        critic=critic,
        threshold=threshold,
        enable_refinement=not args.no_refine,
    )
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2), encoding="utf-8")

    print(
        f"[agents] eval mode={report['mode']} probes={report['probes']} "
        f"writer={report['writer']} critic={report['critic']} passed={report['passed']}"
    )
    print(f"[agents] verdicts={report['verdicts']}")
    for gate, ok in report["gates"].items():
        val = report["rates"].get(gate)
        print(f"[agents]   gate {gate:28s}: {'PASS' if ok else 'FAIL'} (rate={val})")
    if report["critic_benchmark"] is not None:
        cb = report["critic_benchmark"]
        print(
            f"[agents] critic benchmark: recall={cb['critic_flaw_recall']} "
            f"combined_recall={cb['combined_gate_flaw_recall']} "
            f"clean_controls={cb['clean_control_pass_rate']}"
        )
    print(f"[agents] wrote {args.out}")
    return 0 if report["passed"] else 1


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "assess":
        return _cmd_assess(args)
    if args.command == "brief":
        return _cmd_brief(args)
    if args.command == "seed-recipients":
        return _cmd_seed_recipients(args)
    if args.command == "decide":
        return _cmd_decide(args)
    if args.command == "outcome":
        return _cmd_outcome(args)
    if args.command == "status":
        return _cmd_status(args)
    if args.command == "eval":
        return _cmd_eval(args)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
