"""Same seed → same hunt, whatever `--jobs` is (PLAN M4). U1 is left out: os.urandom decides
its outcomes, and an outcome changes which Phase B groups still need running (D32)."""

import shutil
from pathlib import Path

from flaky_anything.hunt import Budget, hunt
from flaky_anything.selection import collect

CORPUS = Path(__file__).parents[1] / "corpus" / "project"
U1 = "tests/test_seeds.py::test_uses_os_urandom"


def test_same_seed_gives_the_same_report_at_any_jobs(tmp_path: Path) -> None:
    reports = []
    for jobs in (1, 4):
        root = tmp_path / f"jobs{jobs}" / "project"
        shutil.copytree(CORPUS, root)
        nodeids = [n for n in collect(root) if n != U1]
        reports.append(hunt(root, nodeids, seed=3, budget=Budget(max_trials=40), jobs=jobs))
    assert reports[0] == reports[1]
    assert reports[0].trials == 40  # the budget bound
    assert reports[0].flaky  # and it found things


def test_tests_that_never_ran_are_reported(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("")
    (tmp_path / "test_x.py").write_text(
        "import os, pytest\n"
        "def test_ok(): pass\n"
        "@pytest.mark.parametrize('pid', [os.getpid()])\n"
        "def test_unstable(pid): pass\n"
    )
    report = hunt(tmp_path, seed=0, budget=Budget(max_trials=3))
    assert report.trial_errors == 0
    assert report.flaky == report.broken == []
    [gone] = report.never_ran
    assert gone.startswith("test_x.py::test_unstable[")
