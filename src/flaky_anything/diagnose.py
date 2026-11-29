"""Replay + knob ablation + polluter bisection -> Diagnosis (ARCHITECTURE.md §Diagnosis)."""

import sys
from collections.abc import Callable, Sequence
from datetime import timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import BaseModel

from flaky_anything.config import OrderSpec, TrialConfig
from flaky_anything.errors import FlakyAnythingError
from flaky_anything.hunt import FAILING, Budget, run_and_store
from flaky_anything.knobs.base import Knob, replace
from flaky_anything.knobs.clock import edge_class, edges
from flaky_anything.knobs.order import explicit
from flaky_anything.knobs.registry import KNOBS
from flaky_anything.selection import collect
from flaky_anything.store import Store

REPLAYS = 10
BISECT_REPLAYS = 3  # R': each bisection step, so residual noise cannot steer the search
# Day-end edges nest (every year end is a month end, every month end a midnight): try the more
# general classes first, so a month-end bug caught on Dec 31 is reported as month end (D41).
MORE_GENERAL = {
    "year_end": ("midnight", "month_end"),
    "month_end": ("midnight",),
    "leap_day": ("midnight",),
}
DDMIN_CHECKS = 50  # ddmin is O(n²) steps; x BISECT_REPLAYS trials, then report order:combined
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
    is the whole `selection` in collection order, what plain `pytest` runs (D34). The tz reset
    keeps the clock's local wall time (D39)."""
    if knob.name == "order":
        return replace(config, nodeids=list(selection), order=OrderSpec())
    reset_config = knob.apply(config, knob.baseline())
    instant = config.clock.instant
    if knob.name == "tz" and instant is not None:
        # Clock edges are local (D28): keep the wall time, so a month-end bug seen in Kolkata is
        # still at month end in UTC and stays a clock bug, not a tz one (D39).
        wall = instant.astimezone(ZoneInfo(config.tz or "UTC")).replace(tzinfo=timezone.utc)
        reset_config = replace(
            reset_config, clock=config.clock.model_copy(update={"instant": wall})
        )
    return reset_config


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


class Minimal(BaseModel):
    """The smallest config found that still fails deterministically, and what it pins down."""

    config: TrialConfig
    polluter: str | None = None  # [polluter, victim] fails, [victim] passes
    brittle: bool = False  # the victim fails alone: it needs another test to pass
    state_setter: str | None = None  # [state_setter, victim] passes
    edge: str | None = None  # clock edge class of the instant, in the trial's tz
    # No single polluter/state-setter: the smallest set of tests found that does it together.
    combination: list[str] = []
    capped: bool = False  # ddmin hit DDMIN_CHECKS: `combination` is small, not proven minimal
    replays: list[Replay] = []


def bisect(candidates: Sequence[str], keeps: Callable[[list[str]], bool]) -> str | None:
    """The single candidate c with keeps([c]), by halving; None if neither half keeps (no
    single test explains it: minimisation (b)). The caller knows keeps(candidates) holds."""
    cands = list(candidates)
    if len(cands) == 1:
        return cands[0] if keeps(cands) else None
    while len(cands) > 1:
        half = len(cands) // 2
        if keeps(cands[:half]):
            cands = cands[:half]
        elif keeps(cands[half:]):
            cands = cands[half:]
        else:
            return None
    return cands[0] if cands else None


def ddmin(
    candidates: Sequence[str], keeps: Callable[[list[str]], bool], max_checks: int = DDMIN_CHECKS
) -> tuple[list[str], bool]:
    """Zeller's ddmin: a 1-minimal subset (run order kept) with keeps(subset), and whether
    `max_checks` stopped it early. The caller knows keeps(candidates) holds."""
    cands, n, checks = list(candidates), 2, 0
    while len(cands) >= 2:
        size = -(-len(cands) // n)  # ceil
        chunks = [cands[i : i + size] for i in range(0, len(cands), size)]
        complements = [[c for c in cands if c not in ch] for ch in chunks] if n > 2 else []
        for i, sub in enumerate(chunks + complements):
            if checks == max_checks:
                return cands, True
            checks += 1
            if keeps(sub):
                cands, n = sub, (2 if i < len(chunks) else max(n - 1, 2))
                break
        else:
            if n >= len(cands):
                break
            n = min(2 * n, len(cands))
    return cands, False


def minimise(
    ablation: Ablation,
    nodeid: str,
    selection: Sequence[str],
    project_root: Path,
    store: Store,
    runs: int = BISECT_REPLAYS,
    jobs: int = 1,
    python: str = sys.executable,
) -> Minimal:
    """Shrink the ablated config per necessary knob (ARCHITECTURE §Polluter bisection).
    Seeds and tz keep their value; the clock keeps its instant and names its edge class."""
    cfg = ablation.config
    replays: list[Replay] = []

    def check(nodeids: Sequence[str]) -> Replay:
        replays.append(
            replay(explicit(cfg, nodeids), nodeid, project_root, store, runs, jobs, python)
        )
        return replays[-1]

    edge = None
    if "clock" in ablation.necessary_knobs and cfg.clock.instant is not None:
        tz = cfg.tz or "UTC"
        edge = edge_class(cfg.clock.instant, tz)
        for general in MORE_GENERAL.get(edge, ()):
            same_year = [t for t in edges(tz)[general] if t.year == cfg.clock.instant.year]
            clock = cfg.clock.model_copy(update={"instant": (same_year or edges(tz)[general])[0]})
            candidate = replace(cfg, clock=clock)
            rep = replay(candidate, nodeid, project_root, store, runs, jobs, python)
            replays.append(rep)
            if rep.deterministic:
                cfg, edge = candidate, general
                break
    fails_alone = cfg.nodeids == [nodeid] or check([nodeid]).deterministic
    alone = explicit(cfg, [nodeid])
    if "order" not in ablation.necessary_knobs:
        return Minimal(config=alone if fails_alone else cfg, edge=edge, replays=replays)
    if fails_alone:  # brittle: collection order passes, so a state-setter runs before it there
        before = list(selection[: list(selection).index(nodeid)])

        def passes(c: list[str]) -> bool:
            return not check([*c, nodeid]).failed_trial_ids

        setter = bisect(before, passes)
        combo, capped = ([], False) if setter else ddmin(before, passes)
        return Minimal(
            config=alone,
            brittle=True,
            state_setter=setter,
            combination=combo,
            capped=capped,
            edge=edge,
            replays=replays,
        )
    trial = store.failing_trial(cfg.config_id, nodeid)
    if trial is None:
        raise ValueError(f"no stored failing trial of {cfg.config_id} for {nodeid}")
    ran = [r.nodeid for r in trial.results]
    candidates = ran[: ran.index(nodeid)]

    def fails(c: list[str]) -> bool:
        return check([*c, nodeid]).deterministic

    polluter = bisect(candidates, fails)
    combo, capped = ([], False) if polluter else ddmin(candidates, fails)
    config = explicit(cfg, [polluter, nodeid] if polluter else [*combo, nodeid])
    return Minimal(
        config=config,
        polluter=polluter,
        combination=combo,
        capped=capped,
        edge=edge,
        replays=replays,
    )


SINGLE_KNOB = {"tz": "tz", "hash_seed": "seed:hash", "random_seed": "seed:random"}


def classify(replay: Replay, ablation: Ablation | None, minimal: Minimal | None) -> str:
    """Root-cause category (ground_truth.toml vocabulary) from the diagnosis evidence."""
    if not replay.deterministic or ablation is None or minimal is None:
        return "uncontrolled"
    knobs = ablation.necessary_knobs
    if not knobs:  # fails with every knob at baseline: what made it pass is outside our knobs
        return "uncontrolled"
    if len(knobs) > 1:
        return "combined"
    knob = knobs[0]
    if knob == "order":
        if minimal.capped:
            return "order:combined"
        return "order:brittle" if minimal.brittle else "order:victim"
    if knob == "clock":
        return f"time:{minimal.edge or 'ordinary'}"
    return SINGLE_KNOB[knob]


class Diagnosis(BaseModel):
    """Why `nodeid` fails, with the evidence (every replay is a stored trial)."""

    nodeid: str
    category: str
    config_id: str  # the failing config that was diagnosed
    measured_rate: float  # its replay fail rate
    signature_id: str | None  # failure signature in that config's first failing trial
    necessary_knobs: list[str] = []
    minimal_config: TrialConfig | None = None  # None when uncontrolled: nothing to reproduce
    polluter: str | None = None
    state_setter: str | None = None
    combination: list[str] = []
    explanation: list[str] = []  # Knob.describe of each necessary knob in the minimal config
    replay: Replay
    ablation: Ablation | None = None
    minimal: Minimal | None = None


def diagnose(
    project_root: Path,
    nodeid: str,
    config_id: str | None = None,
    replays: int = REPLAYS,
    bisect_replays: int = BISECT_REPLAYS,
    jobs: int = 1,
    python: str = sys.executable,
) -> Diagnosis:
    """Replay → ablate → minimise → classify one failing config of `nodeid` (default: the
    oldest it failed under), and persist the result as the node id's latest diagnosis."""
    with Store(project_root) as store:
        if config_id is None:
            failing = store.failing_config_ids(nodeid)
            if not failing:
                raise FlakyAnythingError(
                    f"no stored failure of {nodeid}",
                    hint="run `flaky-anything hunt` first, or pass --config-id",
                )
            config_id = failing[0]
        config = store.config(config_id)
        trial = store.failing_trial(config_id, nodeid)
        sig = store.signature_of(trial.trial_id, nodeid) if trial else None
        rep = replay(config, nodeid, project_root, store, replays, jobs, python)
        result = Diagnosis(
            nodeid=nodeid,
            category=classify(rep, None, None),
            config_id=config_id,
            measured_rate=rep.rate,
            signature_id=sig.id if sig else None,
            replay=rep,
        )
        if rep.deterministic:
            selection = collect(project_root, python=python)
            if nodeid not in selection:
                raise FlakyAnythingError(
                    f"{nodeid} is not collected any more", hint="check the node id"
                )
            abl = ablate(config, nodeid, selection, project_root, store, replays, jobs, python)
            mini = minimise(
                abl, nodeid, selection, project_root, store, bisect_replays, jobs, python
            )
            result = result.model_copy(
                update={
                    "category": classify(rep, abl, mini),
                    "necessary_knobs": abl.necessary_knobs,
                    "minimal_config": mini.config,
                    "polluter": mini.polluter,
                    "state_setter": mini.state_setter,
                    "combination": mini.combination,
                    "explanation": [
                        k.describe(getattr(mini.config, k.name))
                        for k in KNOBS
                        if k.name in abl.necessary_knobs
                    ],
                    "ablation": abl,
                    "minimal": mini,
                }
            )
        store.save_diagnosis(nodeid, result.model_dump_json())
    return result


def load_diagnosis(project_root: Path, nodeid: str) -> Diagnosis:
    with Store(project_root) as store:
        raw = store.load_diagnosis(nodeid)
    if raw is None:
        raise FlakyAnythingError(
            f"no diagnosis of {nodeid}", hint=f"run `flaky-anything diagnose {nodeid}` first"
        )
    return Diagnosis.model_validate_json(raw)
