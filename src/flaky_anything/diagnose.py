"""Replay + knob ablation + polluter bisection -> Diagnosis (ARCHITECTURE.md §Diagnosis)."""

import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from flaky_anything.config import OrderSpec, TrialConfig
from flaky_anything.errors import FlakyAnythingError
from flaky_anything.hunt import FAILING, Budget, run_and_store
from flaky_anything.knobs.base import Knob, replace
from flaky_anything.knobs.registry import KNOBS
from flaky_anything.store import Store

REPLAYS = 10
DETERMINISTIC = 0.9  # replay fail rate at/above which the knobs explain the failure


class Replay(BaseModel):
    """`nodeid` under `config_id`, rerun `runs` times; trial ids of the reruns it failed in."""

    config_id: str
    nodeid: str
    trial_ids: list[str]
    failed_trial_ids: list[str]

    @property
    def rate(self) -> float:
        return len(self.failed_trial_ids) / len(self.trial_ids)

    @property
    def deterministic(self) -> bool:
        return self.rate >= DETERMINISTIC


def replay(
    config: TrialConfig,
    nodeid: str,
    project_root: Path,
    store: Store,
    runs: int = REPLAYS,
    jobs: int = 1,
    python: str = sys.executable,
) -> Replay:
    """Rerun `config` `runs` times (each trial stored) and count the failures of `nodeid`.
    A test that did not report is not a failure: we only claim what we saw (hard rule 4)."""
    if runs < 1:
        raise FlakyAnythingError(f"--replays must be >= 1, got {runs}")
    if nodeid not in config.nodeids:
        raise ValueError(f"{nodeid} is not part of config {config.config_id}")
    results = run_and_store([config] * runs, project_root, store, Budget(), jobs, python)
    failed = [
        res.trial_id
        for res in results
        if any(r.nodeid == nodeid and r.outcome in FAILING for r in res.results)
    ]
    return Replay(
        config_id=config.config_id,
        nodeid=nodeid,
        trial_ids=[res.trial_id for res in results],
        failed_trial_ids=failed,
    )


class AblationStep(BaseModel):
    """`knob` reset to baseline on the then-current config, replayed: still failing → dropped."""

    knob: str
    replay: Replay
    necessary: bool


class Ablation(BaseModel):
    necessary_knobs: list[str]  # registry order
    config: TrialConfig  # the failing config with every unnecessary knob at baseline
    steps: list[AblationStep]


def reset(config: TrialConfig, knob: Knob[Any], selection: Sequence[str]) -> TrialConfig:
    """`config` with `knob` at baseline. The order knob covers which tests run too: its baseline
    is the whole `selection` in collection order, what plain `pytest` runs (D34)."""
    if knob.name == "order":
        return replace(config, nodeids=list(selection), order=OrderSpec())
    return knob.apply(config, knob.baseline())


def ablate(
    config: TrialConfig,
    nodeid: str,
    selection: Sequence[str],
    project_root: Path,
    store: Store,
    runs: int = REPLAYS,
    jobs: int = 1,
    python: str = sys.executable,
    knobs: Sequence[Knob[Any]] = KNOBS,
) -> Ablation:
    """Reset knobs one at a time; keep a knob only if the reset stops `nodeid` failing
    deterministically. `config` must already replay deterministically (see `replay`).
    Passes repeat while a drop came after a keep: a kept knob may not be needed any more."""
    if nodeid not in selection:
        raise ValueError(f"{nodeid} is not in the selection")
    steps: list[AblationStep] = []
    necessary: set[str] = set()
    again = True
    while again:
        again, kept = False, False
        for knob in knobs:
            candidate = reset(config, knob, selection)
            if candidate == config:
                necessary.discard(knob.name)  # at baseline already: nothing to blame
                continue
            rep = replay(candidate, nodeid, project_root, store, runs, jobs, python)
            steps.append(AblationStep(knob=knob.name, replay=rep, necessary=not rep.deterministic))
            if rep.deterministic:  # ponytail: a partial rate (0 < r < 0.9) counts as necessary
                config = candidate
                necessary.discard(knob.name)
                again = again or kept
            else:
                necessary.add(knob.name)
                kept = True
    names = [k.name for k in knobs if k.name in necessary]
    return Ablation(necessary_knobs=names, config=config, steps=steps)
