"""ablate() and minimise() with a fake trial runner: the failure is a pure function of the
config, and the run order is `config.nodeids`."""

import itertools
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from flaky_anything import hunt
from flaky_anything.config import ClockSpec, OrderSpec, TrialConfig
from flaky_anything.diagnose import (
    Ablation,
    Minimal,
    ablate,
    bisect,
    ddmin,
    flip,
    minimise,
    replay,
    reset,
)
from flaky_anything.knobs.clock import BASELINE_INSTANT, edge_class
from flaky_anything.knobs.order import explicit
from flaky_anything.knobs.registry import KNOBS, baseline_config
from flaky_anything.runner import TrialResult
from flaky_anything.store import Store
from flaky_anything.trial_plugin import NodeResult

V, P = "t.py::victim", "t.py::polluter"
EDGE = ClockSpec(instant=datetime(2027, 1, 31, 23, 59, 59, 500_000, tzinfo=timezone.utc))
Fails = Callable[[TrialConfig], bool]


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> Callable[[Fails], None]:
    ids = itertools.count()

    def install(fails: Fails) -> None:
        def run_trials(
            configs: Sequence[TrialConfig], *_: object, **__: object
        ) -> list[TrialResult]:
            return [
                TrialResult(
                    trial_id=f"t{next(ids)}",
                    config=c,
                    started_at=datetime(2027, 1, 1, tzinfo=timezone.utc),
                    duration=0.1,
                    status="ok",
                    results=[
                        NodeResult(
                            nodeid=n,
                            outcome="failed" if n == V and fails(c) else "passed",
                            phase="call",
                            duration=0.0,
                        )
                        for n in c.nodeids
                    ],
                )
                for c in configs
            ]

        monkeypatch.setattr(hunt, "run_trials", run_trials)

    return install


SAMPLED = baseline_config([P, V]).model_copy(
    update={
        "order": OrderSpec(mode="explicit"),
        "hash_seed": 5,
        "random_seed": 6,
        "tz": "America/New_York",
        "clock": EDGE,
    }
)


def run(
    tmp_path: Path, config: TrialConfig = SAMPLED, selection: Sequence[str] = (V, P)
) -> Ablation:
    with Store(tmp_path) as store:
        return ablate(config, V, selection, tmp_path, store, runs=2)


def test_combined_knobs_are_both_necessary(fake: Callable[[Fails], None], tmp_path: Path) -> None:
    fake(lambda c: c.tz != "UTC" and c.clock == EDGE)
    result = run(tmp_path)
    assert result.necessary_knobs == ["tz", "clock"]
    assert result.config == baseline_config([V, P]).model_copy(
        update={"tz": "America/New_York", "clock": EDGE}
    )
    assert all(len(s.replay.trial_ids) == 2 for s in result.steps)


def test_order_baseline_is_the_selection_in_collection_order(
    fake: Callable[[Fails], None], tmp_path: Path
) -> None:
    fake(lambda c: c.order.mode == "explicit" and c.nodeids.index(P) < c.nodeids.index(V))
    result = run(tmp_path)
    assert result.necessary_knobs == ["order"]
    assert result.config == baseline_config([P, V]).model_copy(
        update={"order": OrderSpec(mode="explicit")}
    )


def test_a_test_missing_from_its_config_makes_order_necessary(
    fake: Callable[[Fails], None], tmp_path: Path
) -> None:
    fake(lambda c: P not in c.nodeids)  # brittle: fails unless the state-setter P runs
    alone = SAMPLED.model_copy(update={"nodeids": [V], "order": OrderSpec()})
    assert run(tmp_path, alone).necessary_knobs == ["order"]


def test_kept_knob_is_retested_after_a_later_drop(
    fake: Callable[[Fails], None], tmp_path: Path
) -> None:
    fake(lambda c: c.hash_seed != 0 or c.clock.instant == BASELINE_INSTANT)
    result = run(tmp_path, SAMPLED.model_copy(update={"order": OrderSpec(), "nodeids": [V, P]}))
    # pass 1 keeps hash_seed (clock still sampled), drops clock; pass 2 drops hash_seed
    assert [(s.knob, s.necessary) for s in result.steps] == [
        ("hash_seed", True),
        ("random_seed", False),
        ("tz", False),
        ("clock", False),
        ("hash_seed", False),
    ]
    assert result.necessary_knobs == []


def test_victim_must_be_in_the_selection(fake: Callable[[Fails], None], tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="selection"):
        run(tmp_path, selection=[P])


A, S, B, C = "t.py::a", "t.py::setter", "t.py::b", "t.py::c"
SEL = [A, S, V, B, P, C]  # collection order: passes for every fake below
BASE = baseline_config(SEL)


def before(c: TrialConfig, first: str) -> bool:
    return first in c.nodeids and c.nodeids.index(first) < c.nodeids.index(V)


def shrink(tmp_path: Path, necessary: list[str], config: TrialConfig) -> Minimal:
    with Store(tmp_path) as store:
        replay(config, V, tmp_path, store, runs=1)  # what diagnose has stored before minimising
        abl = Ablation(necessary_knobs=necessary, config=config, steps=[])
        return minimise(abl, V, SEL, tmp_path, store, runs=2)


def test_polluter_is_bisected_from_the_tests_that_ran_before(
    fake: Callable[[Fails], None], tmp_path: Path
) -> None:
    fake(lambda c: before(c, P))
    m = shrink(tmp_path, ["order"], explicit(BASE, [A, P, B, S, V, C]))
    assert m.polluter == P
    assert m.config == explicit(BASE, [P, V])
    assert not m.brittle
    assert all(len(r.trial_ids) == 2 for r in m.replays)


def test_brittle_victim_gets_a_state_setter(fake: Callable[[Fails], None], tmp_path: Path) -> None:
    fake(lambda c: not before(c, S))
    m = shrink(tmp_path, ["order"], explicit(BASE, [V]))
    assert m.brittle
    assert m.state_setter == S
    assert m.config == explicit(BASE, [V])
    assert m.polluter is None


def test_no_single_polluter_falls_back_to_ddmin(
    fake: Callable[[Fails], None], tmp_path: Path
) -> None:
    fake(lambda c: before(c, A) and before(c, P))
    m = shrink(tmp_path, ["order"], explicit(BASE, [A, B, S, P, C, V]))
    assert (m.polluter, m.combination, m.capped) == (None, [A, P], False)
    assert m.config == explicit(BASE, [A, P, V])


def test_brittle_victim_needing_two_setters(fake: Callable[[Fails], None], tmp_path: Path) -> None:
    fake(lambda c: not (before(c, A) and before(c, S)))
    m = shrink(tmp_path, ["order"], explicit(BASE, [V]))
    assert (m.brittle, m.state_setter, m.combination) == (True, None, [A, S])
    assert m.config == explicit(BASE, [V])


def test_clock_edge_is_named_in_the_trials_zone(
    fake: Callable[[Fails], None], tmp_path: Path
) -> None:
    kolkata_month_end = ClockSpec(
        instant=datetime(2027, 1, 31, 18, 29, 59, 500_000, tzinfo=timezone.utc)
    )
    fake(lambda c: c.clock == kolkata_month_end)
    cfg = BASE.model_copy(update={"tz": "Asia/Kolkata", "clock": kolkata_month_end})
    m = shrink(tmp_path, ["clock"], cfg)
    assert m.edge == "month_end"
    assert m.config == explicit(cfg, [V])  # order not needed: the victim alone


def test_victim_alone_is_kept_only_if_it_still_fails(
    fake: Callable[[Fails], None], tmp_path: Path
) -> None:
    fake(lambda c: A in c.nodeids)
    assert shrink(tmp_path, [], BASE).config == BASE


def test_bisect_edges() -> None:
    assert bisect([], lambda c: True) is None
    assert bisect(["x"], lambda c: False) is None
    assert bisect(["x", "y", "z"], lambda c: "z" in c) == "z"


def test_ddmin_finds_a_one_minimal_subset_in_run_order() -> None:
    items = [f"t{i}" for i in range(8)]
    calls: list[list[str]] = []

    def keeps(sub: list[str]) -> bool:
        calls.append(sub)
        return {"t1", "t5", "t6"} <= set(sub)

    assert ddmin(items, keeps, max_checks=100) == (["t1", "t5", "t6"], False)
    assert ddmin(["x"], keeps) == (["x"], False)  # nothing to shrink, no checks
    assert len(calls) <= 100


def test_ddmin_stops_at_the_cap_with_a_still_failing_set() -> None:
    items = [f"t{i}" for i in range(16)]
    seen: list[list[str]] = []

    def keeps(sub: list[str]) -> bool:
        seen.append(sub)
        return {"t0", "t15"} <= set(sub)

    combo, capped = ddmin(items, keeps, max_checks=3)
    assert capped
    assert len(seen) == 3
    assert {"t0", "t15"} <= set(combo)


def test_tz_reset_keeps_the_local_wall_time() -> None:
    tz = next(k for k in KNOBS if k.name == "tz")
    kolkata_month_end = datetime(2027, 1, 31, 18, 29, 59, 500_000, tzinfo=timezone.utc)
    cfg = BASE.model_copy(
        update={"tz": "Asia/Kolkata", "clock": ClockSpec(instant=kolkata_month_end)}
    )
    out = reset(cfg, tz, SEL)
    assert out.tz == "UTC"
    assert out.clock.instant == datetime(2027, 1, 31, 23, 59, 59, 500_000, tzinfo=timezone.utc)


def test_month_end_seen_in_another_zone_is_a_clock_bug(
    fake: Callable[[Fails], None], tmp_path: Path
) -> None:
    def at_local_month_end(c: TrialConfig) -> bool:
        assert c.clock.instant is not None
        local = c.clock.instant.astimezone(ZoneInfo(c.tz or "UTC"))
        return (local.day, local.hour, local.minute) == (31, 23, 59)

    fake(at_local_month_end)
    sampled = ClockSpec(instant=datetime(2027, 1, 31, 18, 29, 59, 500_000, tzinfo=timezone.utc))
    cfg = SAMPLED.model_copy(update={"tz": "Asia/Kolkata", "clock": sampled})
    assert run(tmp_path, cfg).necessary_knobs == ["clock"]


def utc_local(c: TrialConfig) -> datetime:
    assert c.clock.instant is not None
    return c.clock.instant + timedelta(milliseconds=500)  # the next instant, at the day boundary


@pytest.mark.parametrize(
    ("bug", "expected"),
    [
        (lambda c: utc_local(c).day == 1, "month_end"),  # next instant is a new month
        (lambda c: utc_local(c).hour == 0, "midnight"),  # next instant is a new day
        (lambda c: utc_local(c).timetuple().tm_yday == 1, "year_end"),  # only a new year
    ],
)
def test_nested_clock_edges_report_the_most_general_class_that_fails(
    bug: Fails, expected: str, fake: Callable[[Fails], None], tmp_path: Path
) -> None:
    fake(bug)
    year_end = ClockSpec(instant=datetime(2027, 12, 31, 23, 59, 59, 500_000, tzinfo=timezone.utc))
    m = shrink(tmp_path, ["clock"], BASE.model_copy(update={"clock": year_end}))
    assert m.edge == expected
    assert m.config.clock.instant is not None
    assert edge_class(m.config.clock.instant, "UTC") == expected
    assert bug(m.config)  # the reported instant still triggers the bug


def test_a_failure_at_the_baseline_value_is_flipped_back(
    fake: Callable[[Fails], None], tmp_path: Path
) -> None:
    """Regression (dogfood dateutil): fails only under tz=UTC, which is the baseline."""
    fake(lambda c: c.tz == "UTC")
    failing = SAMPLED.model_copy(update={"tz": "UTC"})
    with Store(tmp_path) as store:
        abl = ablate(failing, V, (V, P), tmp_path, store, runs=2)
        assert abl.necessary_knobs == []  # every reset still fails: the old "uncontrolled"
        flipped = flip(abl, SAMPLED, V, tmp_path, store, runs=2)
    assert flipped.necessary_knobs == ["tz"]
    assert flipped.passes_with == {"tz": "tz: America/New_York"}
    assert flipped.config == abl.config  # the failing (baseline) config is kept
    assert [s.knob for s in flipped.steps[len(abl.steps) :]] == ["hash_seed", "random_seed", "tz"]


def test_flip_finds_nothing_when_no_single_knob_passes(
    fake: Callable[[Fails], None], tmp_path: Path
) -> None:
    fake(lambda c: True)
    with Store(tmp_path) as store:
        abl = ablate(SAMPLED, V, (V, P), tmp_path, store, runs=2)
        assert flip(abl, SAMPLED, V, tmp_path, store, runs=2).necessary_knobs == []


def test_flipping_tz_keeps_the_local_wall_time(
    fake: Callable[[Fails], None], tmp_path: Path
) -> None:
    """D39 for flip too: a zone flip must not also move the local date/hour."""
    seen: list[TrialConfig] = []
    fake(lambda c: seen.append(c) is None and c.tz == "UTC")
    with Store(tmp_path) as store:
        abl = ablate(SAMPLED.model_copy(update={"tz": "UTC"}), V, (V, P), tmp_path, store, runs=2)
        flip(abl, SAMPLED, V, tmp_path, store, runs=2)
    base = abl.config.clock.instant
    assert base is not None
    [ny] = {c.config_id: c for c in seen if c.tz == "America/New_York"}.values()
    assert ny.clock.instant is not None
    local = ny.clock.instant.astimezone(ZoneInfo("America/New_York"))
    assert local.replace(tzinfo=None) == base.replace(tzinfo=None)


def test_unneeded_order_keeps_a_smaller_test_set(
    fake: Callable[[Fails], None], tmp_path: Path
) -> None:
    """Dogfood dateutil: an alone config grew to the whole selection at the order step."""
    fake(lambda c: c.tz == "America/New_York")
    alone = explicit(SAMPLED, [V])
    with Store(tmp_path) as store:
        result = ablate(alone, V, (V, P, "t.py::other"), tmp_path, store, runs=2)
    assert result.necessary_knobs == ["tz"]
    assert result.config.nodeids == [V]
    assert all(len(s.replay.trial_ids) == 2 for s in result.steps)
