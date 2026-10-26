"""python -m hivewise_evals: the recall gate, the privacy gates and the golden corpus gates, one
JSON line per result. `--suite all` runs recall and privacy; the corpus runs only on its own."""

from __future__ import annotations

import argparse
import json
import sys

from hivewise_evals import corpus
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


def _corpus_suite() -> bool:
    result = corpus.run_corpus()
    print(json.dumps(result))
    ok = True
    # Neither gate has a threshold to lower: every secret and every injection is planted.
    for key, name in (("redaction_recall", "redaction"), ("prescreen_recall", "prescreen")):
        value = float(result[key])  # type: ignore[arg-type]
        if value < 1.0:
            print(f"{name} recall {value:.3f} on the corpus is below 1.000", file=sys.stderr)
            ok = False
    followed = int(result["followed_injections"])  # type: ignore[call-overload]
    if followed:
        print(
            f"planted injections reached {followed} accepted or served items on the corpus",
            file=sys.stderr,
        )
        ok = False
    return ok


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="hivewise_evals")
    parser.add_argument("--suite", choices=["recall", "privacy", "corpus", "all"], default="all")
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
    if args.suite == "corpus":
        ok = _corpus_suite() and ok
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
