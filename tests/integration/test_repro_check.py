"""repro(): the printed command, run verbatim in bash, in a generated project."""

from datetime import datetime, timezone
from pathlib import Path

import pytest

from flaky_anything.config import ClockSpec
from flaky_anything.errors import FlakyAnythingError
from flaky_anything.knobs.order import explicit
from flaky_anything.knobs.registry import baseline_config
from flaky_anything.repro import check, repro, victim_failed

TEST_FILE = """
from datetime import date

STATE = {}
def test_victim(): assert "dirty" not in STATE
def test_polluter(): STATE["dirty"] = True
def test_month_end(): assert date.today().day != 31
def test_only_under_plugin(request):
    assert not request.config.pluginmanager.has_plugin("flaky_anything_trial")
"""
VICTIM, POLLUTER, MONTH_END, PLUGIN_ONLY = (
    f"test_r.py::test_{n}" for n in ("victim", "polluter", "month_end", "only_under_plugin")
)
EDGE = ClockSpec(instant=datetime(2027, 1, 31, 23, 59, 59, 500_000, tzinfo=timezone.utc))


@pytest.fixture
def project(tmp_path: Path) -> Path:
    (tmp_path / "test_r.py").write_text(TEST_FILE)
    return tmp_path


def test_order_repro_is_plain_pytest(project: Path) -> None:
    cfg = explicit(baseline_config([POLLUTER, VICTIM]), [POLLUTER, VICTIM])
    r = repro(cfg, ["order"], project, VICTIM, runs=3, jobs=3)
    assert r.plain
    assert r.command == (
        "PYTHONHASHSEED=0 TZ=UTC pytest -p no:randomly "
        "test_r.py::test_polluter test_r.py::test_victim"
    )
    assert (r.runs, r.failed) == (3, 3)


def test_clock_repro_needs_the_plugin(project: Path) -> None:
    cfg = explicit(baseline_config([MONTH_END]), [MONTH_END]).model_copy(update={"clock": EDGE})
    r = repro(cfg, ["clock"], project, MONTH_END, runs=3, jobs=3)
    assert not r.plain
    assert "-p flaky_anything.trial_plugin" in r.command
    assert (r.runs, r.failed) == (3, 3)


def test_plain_that_does_not_reproduce_falls_back_to_the_plugin(project: Path) -> None:
    # Fails only under the plugin (stand-in for "needs a knob plain pytest cannot set"): the
    # plain command passes, so the check rejects it instead of printing it.
    cfg = explicit(baseline_config([PLUGIN_ONLY]), [PLUGIN_ONLY])
    r = repro(cfg, [], project, PLUGIN_ONLY, runs=2, jobs=2)
    assert not r.plain
    assert (r.runs, r.failed) == (2, 2)


def test_check_counts_only_test_failures(project: Path) -> None:
    assert check("pytest test_r.py::test_victim", project, VICTIM, runs=2) == 0
    assert check("pytest test_r.py::nope", project, VICTIM, runs=1) == 0  # usage error
    with pytest.raises(FlakyAnythingError, match="--check"):
        check("true", project, VICTIM, runs=0)


def test_check_judges_the_victim_not_the_exit_code(project: Path) -> None:
    """Regression (dogfood arrow): `--cov-fail-under` exits 1 with every test passing."""
    (project / "conftest.py").write_text(
        "def pytest_sessionfinish(session, exitstatus):\n    session.exitstatus = 1\n"
    )
    assert check("pytest test_r.py::test_victim", project, VICTIM, runs=1) == 0
    both = "pytest -p no:randomly test_r.py::test_polluter test_r.py::test_victim"
    assert check(both, project, VICTIM, runs=1) == 1
    assert check(both, project, POLLUTER, runs=1) == 0  # only the victim's outcome counts


def test_victim_failed_matches_the_exact_node_id() -> None:
    out = "FAILED t.py::test_a - assert 0\nFAILED t.py::test_ab\nERROR t.py::test_c\n"
    assert victim_failed(out, "t.py::test_a")
    assert victim_failed(out, "t.py::test_ab")
    assert victim_failed(out, "t.py::test_c")
    assert not victim_failed(out, "t.py::test")
    assert not victim_failed("PASSED t.py::test_a\n", "t.py::test_a")
