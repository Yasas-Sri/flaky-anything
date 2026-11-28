"""ablate() with a fake trial runner: the failure is a pure function of the config."""

import itertools
from collections.abc import Callable, Sequence
from datetime import datetime, timezone
from pathlib import Path

import pytest

from flaky_anything import hunt
from flaky_anything.config import ClockSpec, OrderSpec, TrialConfig
from flaky_anything.diagnose import Ablation, ablate
from flaky_anything.knobs.clock import BASELINE_INSTANT
from flaky_anything.knobs.registry import baseline_config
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
