"""CLI entry point for FirmAware's Agentic Workflow (`python -m firmaware.agents`)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import pandas as pd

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
from .orchestrator import run_orchestrator

DEFAULT_METADATA = Path("demo") / "artifacts" / "metadata.json"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m firmaware.agents")
    commands = parser.add_subparsers(dest="command", required=True)

    assess_cmd = commands.add_parser(
        "assess", help="run ML, Policy, RAG, Checker, and deterministic verdict for one deployment"
    )
    assess_cmd.add_argument("deployment_id")
    assess_cmd.add_argument("--corpus", type=Path, default=DEFAULT_CORPUS)
    assess_cmd.add_argument("--upcoming", type=Path, default=DEFAULT_UPCOMING)
    assess_cmd.add_argument("--scores", type=Path, default=DEFAULT_SCORES)
    assess_cmd.add_argument("--metadata", type=Path, default=DEFAULT_METADATA)
    assess_cmd.add_argument("--no-generate", action="store_true", help="run deterministic checks only")
    assess_cmd.add_argument("--no-refine", action="store_true", help="disable 1-hop RAG refinement")
    assess_cmd.add_argument("--out", type=Path, help="optional JSON path for the full assessment")
    return parser


def _load_threshold(metadata_path: Path) -> float | None:
    if not metadata_path.exists():
        return None
    data = json.loads(metadata_path.read_text(encoding="utf-8"))
    raw = data.get("threshold")
    return float(raw) if raw is not None else None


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


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "assess":
        return _cmd_assess(args)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
