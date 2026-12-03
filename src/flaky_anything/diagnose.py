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
from flaky_anything.runner import TrialResult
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
    # Set by `flip`: the baseline value itself fails; knob -> describe(the value it passes with)
    passes_with: dict[str, str] = {}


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
                if knob.name == "order":
                    # Order is not needed: keep the smaller test set (in collection order) if it
                    # still fails, so later steps don't replay the whole selection (dogfood:
                    # dateutil re-ran a 2918-test file 160 times).
                    same = replace(config, order=OrderSpec())
                    if len(same.nodeids) < len(candidate.nodeids):
                        srep = replay(same, nodeid, project_root, store, runs, jobs, python)
                        steps.append(AblationStep(knob="order", replay=srep, necessary=False))
                        if srep.deterministic:
                            candidate = same
                config = candidate
                necessary.discard(knob.name)
                again = again or kept
            else:
                necessary.add(knob.name)
                kept = True
    names = [k.name for k in knobs if k.name in necessary]
    return Ablation(necessary_knobs=names, config=config, steps=steps)


def flip(
    ablation: Ablation,
    passing: TrialConfig,
    nodeid: str,
    project_root: Path,
    store: Store,
    runs: int = REPLAYS,
    jobs: int = 1,
    python: str = sys.executable,
    knobs: Sequence[Knob[Any]] = KNOBS,
) -> Ablation:
    """Ablation found nothing: `nodeid` still fails with every knob at baseline. The baseline
    value itself may be the failing one (dogfood: a test failing only under tz=UTC). Apply one
    knob at a time from `passing`, a config it passed under; the first whose value stops the
    failure is necessary, its failing value being the baseline's."""
    # ponytail: order is not flipped (minimise assumes collection order passes) and only single
    # knobs are tried; pairs and order when a real suite needs them
    steps = list(ablation.steps)
    cfg = ablation.config
    for knob in knobs:
        value = getattr(passing, knob.name)
        candidate = knob.apply(cfg, value)
        if knob.name == "order" or candidate == cfg:
            continue
        if knob.name == "tz" and cfg.clock.instant is not None:  # keep the local wall time (D39)
            wall = cfg.clock.instant.astimezone(ZoneInfo(cfg.tz or "UTC")).replace(tzinfo=None)
            instant = wall.replace(tzinfo=ZoneInfo(value or "UTC")).astimezone(timezone.utc)
            candidate = replace(candidate, clock=cfg.clock.model_copy(update={"instant": instant}))
        # at least REPLAYS runs: "passes" here is a claim that this value fixes it
        rep = replay(candidate, nodeid, project_root, store, max(runs, REPLAYS), jobs, python)
        passes = rep.rate <= 1 - DETERMINISTIC
        steps.append(AblationStep(knob=knob.name, replay=rep, necessary=passes))
        if passes:
            return ablation.model_copy(
                update={
                    "necessary_knobs": [knob.name],
                    "steps": steps,
                    "passes_with": {knob.name: knob.describe(value)},
                }
            )
    return ablation.model_copy(update={"steps": steps})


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
    if not knobs:  # fails at baseline and no single knob value flips it: outside our knobs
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


def _file(nodeid: str) -> str:
    return nodeid.split("::", 1)[0]


def narrow(config: TrialConfig, ran: Sequence[str], nodeid: str) -> TrialConfig | None:
    """`config` cut to the tests of `nodeid`'s file that ran up to it, in run order (`ran`: a
    failing trial's run order). Tests after the victim cannot affect it, most order bugs live
    in one file, and one file replays in a fraction of the suite's time. None if no smaller."""
    before = list(ran[: list(ran).index(nodeid) + 1]) if nodeid in ran else []
    mine = [n for n in before if _file(n) == _file(nodeid)]
    return explicit(config, mine) if mine and mine != config.nodeids else None


def _ran_other_files_first(trial: TrialResult, nodeid: str) -> bool:
    ran = [r.nodeid for r in trial.results]
    return any(_file(n) != _file(nodeid) for n in ran[: ran.index(nodeid)])


class Diagnosis(BaseModel):
    """Why `nodeid` fails, with the evidence (every replay is a stored trial)."""

    nodeid: str
    category: str
    config_id: str  # the failing config that was diagnosed (`replay` may be of a narrowed copy)
    measured_rate: float  # fail rate of `replay`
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
        # The victim's own file first (fast); the whole failing config if that does not fail
        # deterministically, or fails for a reason no knob explains (e.g. a state-setter that
        # lives in another file).
        small = narrow(config, [r.nodeid for r in trial.results], nodeid) if trial else None
        # the victim alone first: most non-order bugs fail alone, and one test replays fastest
        only = explicit(config, [nodeid])
        alone = None if only in (small, config) else only
        selection: list[str] | None = None
        for cfg in [c for c in (alone, small, config) if c is not None]:
            rep = replay(cfg, nodeid, project_root, store, replays, jobs, python)
            result = Diagnosis(
                nodeid=nodeid,
                category=classify(rep, None, None),
                config_id=config_id,
                measured_rate=rep.rate,
                signature_id=sig.id if sig else None,
                replay=rep,
            )
            if not rep.deterministic:
                continue
            if cfg is not config and sig is not None:
                got = store.signature_of(rep.failed_trial_ids[0], nodeid)
                # same exception at the same place; messages may differ (they print state)
                if got is None or (got.exc_type, got.normalized_frames) != (
                    sig.exc_type,
                    sig.normalized_frames,
                ):
                    continue  # the file alone fails differently from the hunt's run
            if selection is None:
                selection = collect(project_root, python=python)
                if nodeid not in selection:
                    raise FlakyAnythingError(
                        f"{nodeid} is not collected any more", hint="check the node id"
                    )
            # order baseline of a narrowed config: its file in collection order
            mine = [n for n in selection if _file(n) == _file(nodeid)]
            sel = selection if cfg is config else mine
            abl = ablate(cfg, nodeid, sel, project_root, store, replays, jobs, python)
            failed_under = set(store.failing_config_ids(nodeid))
            passing = [c for c in store.passing_config_ids(nodeid) if c not in failed_under]
            if not abl.necessary_knobs and passing:
                abl = flip(
                    abl,
                    store.config(passing[0]),
                    nodeid,
                    project_root,
                    store,
                    replays,
                    jobs,
                    python,
                )
            if cfg is not config and not abl.necessary_knobs:
                continue
            if cfg is alone and "order" in abl.necessary_knobs:
                continue  # order needs the other tests: diagnose with them
            mini = minimise(abl, nodeid, sel, project_root, store, bisect_replays, jobs, python)
            if cfg is small and mini.brittle and trial and _ran_other_files_first(trial, nodeid):
                continue  # the missing state may come from another file: use the whole run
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
                        + (
                            f" (passes with {abl.passes_with[k.name]})"
                            if k.name in abl.passes_with
                            else ""
                        )
                        for k in KNOBS
                        if k.name in abl.necessary_knobs
                    ],
                    "ablation": abl,
                    "minimal": mini,
                }
            )
            break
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
