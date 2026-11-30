"""Verify: prove a fix (ARCHITECTURE.md §verify). The stored reproducer must now pass, then
N perturbed trials must all pass; the claim is the zero-failure bound from stats.py."""

import random
import sys
from collections.abc import Callable
from pathlib import Path

from pydantic import BaseModel

from flaky_anything.config import TrialConfig
from flaky_anything.diagnose import REPLAYS, Diagnosis, load_diagnosis, replay
from flaky_anything.errors import FlakyAnythingError
from flaky_anything.hunt import FAILING, Budget, run_and_store, sample_config
from flaky_anything.knobs.registry import DEFAULT, baseline_config, select
from flaky_anything.stats import zero_failure_upper_bound
from flaky_anything.store import Store

RUNS = 500


class Verification(BaseModel):
    nodeid: str
    repro_runs: int  # 0 when the diagnosis has no reproducer (uncontrolled)
    repro_failures: int
    runs: int  # perturbed trials actually run (stops at the first failure)
    failures: int
    confidence: float
    bound: float | None  # failure rate < bound, only claimed after 0/runs failures
    failing_config: TrialConfig | None  # first config that failed: repro or perturbed

    @property
    def passed(self) -> bool:
        return self.bound is not None


def verify(
    project_root: Path,
    nodeid: str,
    runs: int = RUNS,
    confidence: float = 0.95,
    repro_runs: int = REPLAYS,
    seed: int = 0,
    jobs: int = 1,
    python: str = sys.executable,
    progress: Callable[[int], None] = lambda done: None,
) -> Verification:
    """(1) the diagnosed minimal config passes `repro_runs` times; (2) `runs` trials of its
    tests with every knob sampled from `random.Random(seed)` pass. Stops at the first failure."""
    d = load_diagnosis(project_root, nodeid)
    return verify_diagnosis(
        project_root, d, runs, confidence, repro_runs, seed, jobs, python, progress
    )


def verify_diagnosis(
    project_root: Path,
    d: Diagnosis,
    runs: int = RUNS,
    confidence: float = 0.95,
    repro_runs: int = REPLAYS,
    seed: int = 0,
    jobs: int = 1,
    python: str = sys.executable,
    progress: Callable[[int], None] = lambda done: None,
) -> Verification:
    """`verify` of an in-memory diagnosis; trials run (and are stored) in `project_root`,
    e.g. a fix worktree."""
    if runs < 1:
        raise FlakyAnythingError(f"--runs must be >= 1, got {runs}")
    nodeid = d.nodeid
    with Store(project_root) as store:
        rep_failed = 0
        if d.minimal_config is not None:
            rep = replay(d.minimal_config, nodeid, project_root, store, repro_runs, jobs, python)
            rep_failed = len(rep.failed_trial_ids)
            if rep_failed:
                return Verification(
                    nodeid=nodeid,
                    repro_runs=repro_runs,
                    repro_failures=rep_failed,
                    runs=0,
                    failures=0,
                    confidence=confidence,
                    bound=None,
                    failing_config=d.minimal_config,
                )
        # ponytail: perturb only the tests the diagnosis needs (victim + polluter/setter);
        # widen to the whole selection if a fix could move the dependency elsewhere
        tests = (d.minimal_config or store.config(d.config_id)).nodeids
        rng, knobs = random.Random(seed), select(DEFAULT)
        base = baseline_config(tests)
        done = 0
        while done < runs:
            chunk = [sample_config(base, knobs, rng) for _ in range(min(jobs, runs - done))]
            results = run_and_store(chunk, project_root, store, Budget(), jobs, python)
            done += len(results)
            progress(done)
            bad = [
                res.config
                for res in results
                if any(r.nodeid == nodeid and r.outcome in FAILING for r in res.results)
            ]
            if bad:
                return Verification(
                    nodeid=nodeid,
                    repro_runs=repro_runs if d.minimal_config else 0,
                    repro_failures=0,
                    runs=done,
                    failures=len(bad),
                    confidence=confidence,
                    bound=None,
                    failing_config=bad[0],
                )
    return Verification(
        nodeid=nodeid,
        repro_runs=repro_runs if d.minimal_config else 0,
        repro_failures=0,
        runs=runs,
        failures=0,
        confidence=confidence,
        bound=zero_failure_upper_bound(runs, confidence),
        failing_config=None,
    )
