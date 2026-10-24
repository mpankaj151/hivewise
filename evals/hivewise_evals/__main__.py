"""python -m hivewise_evals: the M1 recall gate."""

from __future__ import annotations

import argparse
import json
import sys

from hivewise_evals.recall import run


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="hivewise_evals")
    parser.add_argument("--threshold", type=float, default=1.0)
    parser.add_argument("--k", type=int, default=5)
    parser.add_argument("--adapter", choices=["memory", "sqlite", "both"], default="both")
    args = parser.parse_args(argv)
    adapters = ["memory", "sqlite"] if args.adapter == "both" else [args.adapter]
    worst = 1.0
    for adapter in adapters:
        result = run(adapter, k=args.k)  # type: ignore[arg-type]
        print(json.dumps(result))
        worst = min(worst, float(result["recall"]))  # type: ignore[arg-type]
    if worst < args.threshold:
        print(f"recall {worst:.3f} is below threshold {args.threshold:.3f}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
