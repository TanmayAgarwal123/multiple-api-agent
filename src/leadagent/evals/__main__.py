"""python -m leadagent.evals: run the harness. Exit code 0: every rule held. 1: a violation. 2: could not run."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
import time
from collections.abc import Sequence
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

from leadagent import logs
from leadagent.evals.invariants import INVARIANTS
from leadagent.evals.runner import Row, run_named, run_seeds
from leadagent.evals.scenarios import SCENARIOS

DEFAULT_SEEDS = 500


def _commit() -> str:
    """The commit under test, marked when the working tree differs from it."""
    git = ["git", "-C", str(Path(__file__).parent)]
    try:
        head = subprocess.run([*git, "rev-parse", "--short", "HEAD"], capture_output=True, text=True, check=True)
        changes = subprocess.run([*git, "status", "--porcelain"], capture_output=True, text=True, check=True)
    except (OSError, subprocess.CalledProcessError):
        return "unknown"
    return head.stdout.strip() + (" + uncommitted changes" if changes.stdout.strip() else "")


def _print_row(row: Row) -> None:
    mark = "FAIL" if row.violations else "ok"
    print(f"  {mark:<5}{row.name:<40}{row.calls:>6}{row.dials:>6}{row.bookings:>9}{row.emails:>7}")


def _print_failure(row: Row) -> None:
    print(f"\n{row.name} broke {len(row.violations)} rule(s):")
    for violation in row.violations:
        print(f"  {violation}")
    print("  what happened:")
    for n, line in enumerate(row.events, 1):
        print(f"  {n:>4}  {line}")
    print(f"  repeat it: uv run python -m leadagent.evals {row.replay} --events")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m leadagent.evals", description=sys.modules["leadagent.evals"].__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--fuzz", type=int, metavar="N", help=f"random runs (default {DEFAULT_SEEDS})")
    parser.add_argument("--seed", type=int, default=0, metavar="N", help="seed of the first random run")
    parser.add_argument("--scenario", action="append", metavar="NAME", help="only this named scenario; repeatable")
    parser.add_argument("--json", type=Path, metavar="PATH", help="also write the results to this file")
    parser.add_argument("--events", action="store_true", help="print every event of every run")
    parser.add_argument("--jobs", type=int, default=0, metavar="N", help="worker processes for the random runs")
    parser.add_argument("--live", action="store_true",
                        help="real Claude models play agent and lead instead (needs ANTHROPIC_API_KEY, costs money)")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    logs.configure()
    known = [s.name for s in SCENARIOS]
    if unknown := [n for n in args.scenario or [] if n not in known]:
        print(f"Unknown scenario {unknown[0]!r}. Known: {', '.join(known)}", file=sys.stderr)
        return 2
    if args.live:
        from leadagent.evals import live

        return asyncio.run(live.main(args.json))

    # Asking for one kind of run alone is how a failure is repeated.
    replaying = args.fuzz == 1 and not args.scenario
    names = args.scenario or ([] if replaying else known)
    seeds = args.fuzz if args.fuzz is not None else 0 if args.scenario else DEFAULT_SEEDS
    jobs = args.jobs or (min(os.cpu_count() or 1, 8) if seeds >= 50 else 1)
    started = time.perf_counter()

    print(f"  {'':<5}{'run':<40}{'calls':>6}{'dials':>6}{'bookings':>9}{'emails':>7}")
    named = []
    for name in names:
        named.append(run_named(name))
        _print_row(named[-1])
    fuzzed = list(run_seeds(range(args.seed, args.seed + seeds), jobs))
    for row in fuzzed:
        if row.violations or args.events:
            _print_row(row)
    if seeds:
        totals = [sum(getattr(r, k) for r in fuzzed) for k in ("calls", "dials", "bookings", "emails")]
        _print_row(Row(f"{seeds} random runs from seed {args.seed}", "", [v for r in fuzzed for v in r.violations],
                       *totals, digest="", events=[]))

    rows = [*named, *fuzzed]
    failed = [r for r in rows if r.violations]
    seconds = round(time.perf_counter() - started, 1)
    if args.events:
        for row in rows:
            print(f"\n{row.name}", *(f"  {line}" for line in row.events), sep="\n")
    for row in failed[:5]:
        _print_failure(row)
    if len(failed) > 5:
        print(f"\n... and {len(failed) - 5} more: {', '.join(r.name for r in failed[5:])}")

    print()
    for name, _ in INVARIANTS:
        broken = sum(any(v.startswith(name) for v in r.violations) for r in rows)
        print(f"  {'FAIL' if broken else 'held'}  {name}{f' ({broken} runs)' if broken else ''}")
    commit = _commit()
    print(f"\n{len(rows) - len(failed)} of {len(rows)} runs passed in {seconds} s (commit {commit}).")
    if args.json:
        args.json.write_text(json.dumps({
            "commit": commit, "finished_at": datetime.now(UTC).isoformat(timespec="seconds"), "seconds": seconds,
            "first_seed": args.seed, "seed_count": seeds, "scenario_count": len(named), "passed": not failed,
            "invariants": [name for name, _ in INVARIANTS],
            "runs": [{k: v for k, v in asdict(r).items() if k != "events" or r.violations} for r in rows],
        }, indent=2))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
