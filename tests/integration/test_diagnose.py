"""replay(), ablate() and minimise() against generated projects, in real subprocesses."""

from pathlib import Path

import pytest

from flaky_anything.config import OrderSpec
from flaky_anything.diagnose import Ablation, ablate, diagnose, load_diagnosis, minimise, replay
from flaky_anything.errors import FlakyAnythingError
from flaky_anything.knobs.order import explicit
from flaky_anything.knobs.registry import baseline_config
from flaky_anything.store import Store

# test_tz fails whenever the local zone is not UTC: our tz knob controls it.
# test_alternating fails on every other run (a counter file): no knob controls it, and it is
# deterministic, so this test never flakes.
TEST_FILE = """
from datetime import datetime, timedelta
from pathlib import Path

def test_tz():
    assert datetime(2027, 6, 16).astimezone().utcoffset() == timedelta(0)

def test_not_utc():
    assert datetime(2027, 6, 16).astimezone().utcoffset() != timedelta(0)

def test_alternating():
    counter = Path(__file__).with_name("counter")
    n = int(counter.read_text()) if counter.exists() else 0
    counter.write_text(str(n + 1))
    assert n % 2 == 0
"""
TZ, ALT = "test_p.py::test_tz", "test_p.py::test_alternating"
NOT_UTC = "test_p.py::test_not_utc"


@pytest.fixture
def project(tmp_path: Path) -> Path:
    (tmp_path / "test_p.py").write_text(TEST_FILE)
    return tmp_path


def test_knob_controlled_failure_replays_deterministically(project: Path) -> None:
    cfg = baseline_config([TZ]).model_copy(update={"tz": "Asia/Kolkata"})
    with Store(project) as store:
        rep = replay(cfg, TZ, project, store, runs=4, jobs=2)
        assert (len(rep.trial_ids), len(rep.failed_trial_ids)) == (4, 4)
        assert rep.deterministic
        assert store.failing_config_ids(TZ) == [cfg.config_id]  # every replay is stored
        passing = replay(baseline_config([TZ]), TZ, project, store, runs=2)
    assert passing.rate == 0
    assert not passing.deterministic


def test_failure_outside_our_knobs_is_not_deterministic(project: Path) -> None:
    with Store(project) as store:
        rep = replay(baseline_config([ALT]), ALT, project, store, runs=10)
    assert rep.rate == 0.5  # runs 2, 4, ... fail
    assert not rep.deterministic


def test_bad_input_is_refused(project: Path) -> None:
    with Store(project) as store:
        with pytest.raises(FlakyAnythingError, match="--replays"):
            replay(baseline_config([TZ]), TZ, project, store, runs=0)
        with pytest.raises(ValueError, match="not part of"):
            replay(baseline_config([TZ]), ALT, project, store)


def test_ablation_keeps_only_the_time_zone(project: Path) -> None:
    sampled = baseline_config([ALT, TZ]).model_copy(
        update={"tz": "Asia/Kolkata", "hash_seed": 7, "order": OrderSpec(mode="shuffle", seed=1)}
    )
    with Store(project) as store:
        result = ablate(sampled, TZ, [TZ], project, store, runs=3, jobs=3)
    assert result.necessary_knobs == ["tz"]
    assert result.config == baseline_config([TZ]).model_copy(update={"tz": "Asia/Kolkata"})
    assert [s.knob for s in result.steps] == ["order", "hash_seed", "tz"]


# Shared module state, file order = collection order, which passes.
ORDER_FILE = """
STATE = {}
def test_a(): pass
def test_setter(): STATE["ready"] = True
def test_victim(): assert "dirty" not in STATE
def test_brittle(): assert STATE.get("ready")
def test_b(): pass
def test_polluter(): STATE["dirty"] = True
"""
SEL = [f"test_o.py::test_{n}" for n in ("a", "setter", "victim", "brittle", "b", "polluter")]
A, SETTER, VICTIM, BRITTLE, B, POLLUTER = SEL


@pytest.mark.parametrize(
    ("victim", "failing_order", "polluter", "setter"),
    [
        (VICTIM, [A, POLLUTER, B, SETTER, VICTIM], POLLUTER, None),
        (BRITTLE, [BRITTLE], None, SETTER),
    ],
)
def test_order_minimisation_finds_polluter_and_state_setter(
    tmp_path: Path, victim: str, failing_order: list[str], polluter: str | None, setter: str | None
) -> None:
    (tmp_path / "test_o.py").write_text(ORDER_FILE)
    cfg = explicit(baseline_config(SEL), failing_order)
    with Store(tmp_path) as store:
        assert replay(cfg, victim, tmp_path, store, runs=1).deterministic
        abl = Ablation(necessary_knobs=["order"], config=cfg, steps=[])
        m = minimise(abl, victim, SEL, tmp_path, store, runs=2, jobs=2)
    assert (m.polluter, m.state_setter, m.brittle) == (polluter, setter, setter is not None)
    assert m.config.nodeids == ([polluter, victim] if polluter else [victim])


def test_diagnose_orchestrates_and_persists(tmp_path: Path) -> None:
    (tmp_path / "test_o.py").write_text(ORDER_FILE)
    failing = explicit(baseline_config(SEL), [A, POLLUTER, B, VICTIM])
    with Store(tmp_path) as store:
        replay(failing, VICTIM, tmp_path, store, runs=1)  # what a hunt leaves behind
    d = diagnose(tmp_path, VICTIM, replays=2, bisect_replays=2, jobs=2)
    assert (d.category, d.polluter, d.necessary_knobs) == ("order:victim", POLLUTER, ["order"])
    assert d.config_id == failing.config_id
    assert d.measured_rate == 1
    assert d.signature_id is not None
    assert d.minimal_config == explicit(failing, [POLLUTER, VICTIM])
    assert d.explanation == ["order: as listed"]
    assert load_diagnosis(tmp_path, VICTIM) == d


def test_uncontrolled_stops_after_replay(project: Path) -> None:
    cfg = baseline_config([ALT])
    with Store(project) as store:
        replay(cfg, ALT, project, store, runs=1)  # run 1 passes (n=0)...
        replay(cfg, ALT, project, store, runs=1)  # ...run 2 fails: a stored failure
    d = diagnose(project, ALT, replays=4)
    assert d.category == "uncontrolled"
    assert d.measured_rate == 0.5
    assert (d.ablation, d.minimal, d.minimal_config) == (None, None, None)


def test_diagnose_needs_a_stored_failure(project: Path) -> None:
    with pytest.raises(FlakyAnythingError, match="no stored failure"):
        diagnose(project, TZ)
    with pytest.raises(FlakyAnythingError, match="no diagnosis"):
        load_diagnosis(project, TZ)


def test_failure_at_the_baseline_tz_is_a_tz_bug(project: Path) -> None:
    """Regression (dogfood dateutil): the test fails only under UTC, our tz baseline. Ablation
    alone found no necessary knob and called it uncontrolled."""
    failing = baseline_config([NOT_UTC])
    passing = failing.model_copy(update={"tz": "Asia/Kolkata", "hash_seed": 7})
    with Store(project) as store:  # what a hunt leaves behind: one failing, one passing trial
        assert replay(failing, NOT_UTC, project, store, runs=1).failed_trial_ids
        assert not replay(passing, NOT_UTC, project, store, runs=1).failed_trial_ids
    d = diagnose(project, NOT_UTC, replays=2, bisect_replays=2, jobs=2)
    assert (d.category, d.necessary_knobs) == ("tz", ["tz"])
    assert d.explanation == ["tz: UTC (passes with tz: Asia/Kolkata)"]
    assert d.minimal_config is not None
    assert d.minimal_config.tz == "UTC"


# -- narrowing to the victim's file (dogfood: arrow/dateutil diagnose took 10-27 min) --------

SHARED = "STATE = {}\n"
FILE_A = 'import shared\ndef test_set(): shared.STATE["ready"] = True\n'
FILE_V = """
import shared
def test_victim_local(): assert "local" not in shared.STATE
def test_victim_cross(): assert "dirty" not in shared.STATE
def test_brittle(): assert shared.STATE.get("ready")
def test_local_polluter(): shared.STATE["local"] = True
"""
FILE_Z = 'import shared\ndef test_dirty(): shared.STATE["dirty"] = True\n'
SET, DIRTY = "test_a.py::test_set", "test_z.py::test_dirty"
V_LOCAL, V_CROSS, BRITTLE, LOCAL = (
    f"test_v.py::test_{n}" for n in ("victim_local", "victim_cross", "brittle", "local_polluter")
)
# Collection order, where every test passes: polluters after their victims, setter before.
ALL = [SET, V_LOCAL, V_CROSS, BRITTLE, LOCAL, DIRTY]


@pytest.fixture
def two_files(tmp_path: Path) -> Path:
    (tmp_path / "shared.py").write_text(SHARED)
    (tmp_path / "test_a.py").write_text(FILE_A)
    (tmp_path / "test_v.py").write_text(FILE_V)
    (tmp_path / "test_z.py").write_text(FILE_Z)
    return tmp_path


def hunted(root: Path, order: list[str], victim: str) -> str:
    """A stored failing run of `victim` in `order`, as a hunt leaves it; its config id."""
    cfg = explicit(baseline_config(ALL), order)
    with Store(root) as store:
        assert replay(cfg, victim, root, store, runs=1).failed_trial_ids
    return cfg.config_id


def test_same_file_polluter_is_diagnosed_on_the_file_alone(two_files: Path) -> None:
    order = [DIRTY, LOCAL, V_LOCAL, SET, V_CROSS, BRITTLE]
    hunted(two_files, order, V_LOCAL)
    d = diagnose(two_files, V_LOCAL, replays=2, bisect_replays=2, jobs=2)
    assert (d.category, d.polluter) == ("order:victim", LOCAL)
    narrowed = explicit(baseline_config(ALL), [LOCAL, V_LOCAL])
    assert d.replay.config_id == narrowed.config_id  # never replayed test_a.py


def test_polluter_in_another_file_falls_back_to_the_whole_run(two_files: Path) -> None:
    order = [DIRTY, V_CROSS, SET, LOCAL, V_LOCAL, BRITTLE]
    failing = hunted(two_files, order, V_CROSS)
    d = diagnose(two_files, V_CROSS, replays=2, bisect_replays=2, jobs=2)
    assert (d.category, d.polluter) == ("order:victim", DIRTY)
    assert d.replay.config_id == failing


def test_setter_in_another_file_falls_back_to_the_whole_run(two_files: Path) -> None:
    order = [LOCAL, BRITTLE, DIRTY, SET, V_LOCAL, V_CROSS]  # setter ran after: fails
    failing = hunted(two_files, order, BRITTLE)
    d = diagnose(two_files, BRITTLE, replays=2, bisect_replays=2, jobs=2)
    assert (d.category, d.state_setter) == ("order:brittle", SET)
    assert d.replay.config_id == failing


def test_non_order_bug_is_diagnosed_on_the_victim_alone(project: Path) -> None:
    failing = baseline_config([NOT_UTC, TZ]).model_copy(update={"tz": "Asia/Kolkata"})
    with Store(project) as store:
        assert replay(failing, TZ, project, store, runs=1).failed_trial_ids
    d = diagnose(project, TZ, replays=2, bisect_replays=2, jobs=2)
    assert (d.category, d.necessary_knobs) == ("tz", ["tz"])
    assert d.replay.config_id == explicit(failing, [TZ]).config_id  # never ran NOT_UTC
    assert d.config_id == failing.config_id
