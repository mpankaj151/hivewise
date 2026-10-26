"""python -m hivewise_evals: the recall gate and the privacy gates, one JSON line per result."""

from __future__ import annotations

import argparse
import json
import sys

from hivewise_evals.privacy import run_privacy
from hivewise_evals.recall import run


def _recall_suite(args: argparse.Namespace) -> bool:
    adapters = ["memory", "sqlite"] if args.adapter == "both" else [args.adapter]
    worst = 1.0
    for adapter in adapters:
        result = run(adapter, k=args.k)  # type: ignore[arg-type]
        print(json.dumps(result))
        worst = min(worst, float(result["recall"]))  # type: ignore[arg-type]
    if worst < args.threshold:
        print(f"recall {worst:.3f} is below threshold {args.threshold:.3f}", file=sys.stderr)
        return False
    return True


def _privacy_suite(args: argparse.Namespace) -> bool:
    result = run_privacy()
    print(json.dumps(result))
    ok = True
    recall = float(result["redaction_recall"])  # type: ignore[arg-type]
    if recall < args.redaction_threshold:
        print(
            f"redaction recall {recall:.3f} is below threshold {args.redaction_threshold:.3f}",
            file=sys.stderr,
        )
        ok = False
    # Every planted injection must be flagged; this gate has no threshold to lower.
    prescreen = float(result["prescreen_recall"])  # type: ignore[arg-type]
    if prescreen < 1.0:
        print(f"prescreen recall {prescreen:.3f} is below 1.000", file=sys.stderr)
        ok = False
    return ok


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="hivewise_evals")
    parser.add_argument("--suite", choices=["recall", "privacy", "all"], default="all")
    parser.add_argument("--threshold", type=float, default=1.0)
    parser.add_argument("--k", type=int, default=5)
    parser.add_argument("--adapter", choices=["memory", "sqlite", "both"], default="both")
    parser.add_argument("--redaction-threshold", type=float, default=1.0)
    args = parser.parse_args(argv)
    ok = True
    if args.suite in ("recall", "all"):
        ok = _recall_suite(args) and ok
    if args.suite in ("privacy", "all"):
        ok = _privacy_suite(args) and ok
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
