"""Runs one scenario or seed in a fresh temporary directory, on simulated time, and keeps plain results."""

from __future__ import annotations

import tempfile
from collections.abc import Callable, Coroutine, Iterator
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from loguru import logger

from leadagent.evals.fuzz import digest, event_lines, run_fuzz
from leadagent.evals.invariants import RunResult
from leadagent.evals.scenarios import SCENARIOS, run_scenario
from leadagent.evals.simloop import run_simulated


@dataclass
class Row:
    """What is kept of a run. Plain data, so it can come back from a worker process."""

    name: str
    replay: str  # the command line that repeats this run alone
    violations: list[str]
    calls: int
    dials: int
    bookings: int
    emails: int
    digest: str
    events: list[str]


def _run(name: str, replay: str, start: Callable[[Path], Coroutine[Any, Any, RunResult]]) -> Row:
    logger.disable("leadagent")  # the runs cause thousands of expected warnings
    try:
        with tempfile.TemporaryDirectory(prefix="leadagent-evals-") as data_dir:
            r = run_simulated(start(Path(data_dir)))
    finally:
        logger.enable("leadagent")
    return Row(name, replay, r.violations, len(r.calls), len(r.dials), len(r.bookings), len(r.emails),
               digest(r.events), event_lines(r.events))


def run_named(name: str) -> Row:
    scenario = next(s for s in SCENARIOS if s.name == name)
    return _run(name, f"--scenario {name}", lambda data_dir: run_scenario(scenario, data_dir))


def run_seed(seed: int) -> Row:
    return _run(f"seed {seed}", f"--fuzz 1 --seed {seed}", lambda data_dir: run_fuzz(seed, data_dir))


def run_seeds(seeds: range, jobs: int) -> Iterator[Row]:
    if jobs <= 1:
        yield from map(run_seed, seeds)
        return
    with ProcessPoolExecutor(jobs) as pool:
        yield from pool.map(run_seed, seeds, chunksize=5)
