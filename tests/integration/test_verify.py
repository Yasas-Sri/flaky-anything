"""verify(): reproducer replay + seeded perturbed runs, in a generated project."""

import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from flaky_anything.cli import app
from flaky_anything.diagnose import Diagnosis, Replay
from flaky_anything.knobs.order import explicit
from flaky_anything.knobs.registry import baseline_config
from flaky_anything.stats import zero_failure_upper_bound
from flaky_anything.store import Store
from flaky_anything.verify import verify

FLAKY = """
STATE = {}
def test_victim(): assert "dirty" not in STATE
def test_polluter(): STATE["dirty"] = True
"""
FIXED = """
STATE = {}
def test_victim(): assert "dirty" not in STATE
def test_polluter():
    STATE["dirty"] = True
    STATE.clear()
"""
V, P = "test_v.py::test_victim", "test_v.py::test_polluter"


def diagnosed(root: Path, source: str, order: list[str]) -> None:
    (root / "test_v.py").write_text(source)
    cfg = explicit(baseline_config([P, V]), order)
    d = Diagnosis(
        nodeid=V,
        category="order:polluter",
        config_id=cfg.config_id,
        measured_rate=1.0,
        signature_id=None,
        necessary_knobs=["order"],
        minimal_config=cfg,
        polluter=P,
        replay=Replay(config_id=cfg.config_id, nodeid=V, trial_ids=["x"], failed_trial_ids=["x"]),
    )
    with Store(root) as store:
        store.save_diagnosis(V, d.model_dump_json())


def test_unfixed_fails_at_the_reproducer(tmp_path: Path) -> None:
    diagnosed(tmp_path, FLAKY, [P, V])
    v = verify(tmp_path, V, runs=50, repro_runs=2, jobs=2)
    assert (v.repro_failures, v.runs, v.passed) == (2, 0, False)
    assert v.failing_config is not None


def test_perturbed_runs_stop_at_the_first_failure(tmp_path: Path) -> None:
    # The stored repro order (V before P) passes; a shuffled order puts P first and fails.
    diagnosed(tmp_path, FLAKY, [V, P])
    v = verify(tmp_path, V, runs=50, repro_runs=1, seed=0)
    assert v.repro_failures == 0
    assert v.failures == 1
    assert 1 <= v.runs < 50
    assert v.failing_config is not None
    assert v.failing_config.order.mode == "shuffle"


def test_fixed_passes_with_the_stats_bound(tmp_path: Path) -> None:
    diagnosed(tmp_path, FIXED, [P, V])
    seen: list[int] = []
    v = verify(tmp_path, V, runs=6, repro_runs=2, jobs=3, progress=seen.append)
    assert v.passed
    assert (v.runs, v.failures) == (6, 0)
    assert v.bound == zero_failure_upper_bound(6, 0.95)
    assert seen == [3, 6]


@pytest.mark.parametrize(("source", "code"), [(FLAKY, 1), (FIXED, 0)])
def test_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str, code: int) -> None:
    diagnosed(tmp_path, source, [P, V])
    (tmp_path / "pyproject.toml").write_text("")
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(
        app, ["verify", V, "--runs", "4", "--jobs", "4", "--python", sys.executable]
    )
    assert result.exit_code == code, result.output
    if code:
        assert "reproducer still fails" in result.output
    else:
        bound = zero_failure_upper_bound(4, 0.95)
        assert f"0/4 failures → failure rate < {bound:.2%} (95% confidence)" in result.output
