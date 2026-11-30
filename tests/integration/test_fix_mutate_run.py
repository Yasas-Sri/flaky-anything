"""mutation_guard(): original vs fixed test against real mutants, in subprocess trials."""

from pathlib import Path

from flaky_anything.fix.mutate import mutation_guard

APP = """\
def bump(n):
    if n > 10:
        return n
    return n + 1
"""
ORIGINAL = """\
from app import bump


def test_bump():
    assert bump(1) == 2
    assert bump(11) == 11
"""
T, V = "tests/test_app.py", "tests/test_app.py::test_bump"


def project(root: Path, test_source: str) -> Path:
    (root / "app.py").write_text(APP)
    (root / "tests").mkdir()
    (root / T).write_text(test_source)
    return root


def test_weakened_fix_lets_mutants_survive(tmp_path: Path) -> None:
    weak = ORIGINAL.replace("    assert bump(1) == 2\n    assert bump(11) == 11", "    bump(1)\n")
    r = mutation_guard(project(tmp_path, weak), V, {T: ORIGINAL})
    assert r.mutants > 0
    assert not r.inconclusive
    assert r.killed_fixed == []
    assert r.survived == sorted(r.killed_original)
    assert not r.ok
    assert not (tmp_path / ".flaky-anything" / "mutation").exists()  # scratch removed
    assert (tmp_path / T).read_text() == weak  # the project itself is untouched


def test_stronger_fix_passes(tmp_path: Path) -> None:
    more = ORIGINAL + "    assert bump(10) == 11\n"
    r = mutation_guard(project(tmp_path, more), V, {T: ORIGINAL})
    assert r.ok
    assert set(r.killed_original) <= set(r.killed_fixed)
    assert (tmp_path / "app.py").read_text() == APP  # mutants restored


def test_original_that_kills_nothing_is_inconclusive(tmp_path: Path) -> None:
    blind = "import app\n\n\ndef test_bump():\n    assert app.__name__ == 'app'\n"
    r = mutation_guard(project(tmp_path, blind), V, {T: blind})
    assert r.inconclusive
    assert r.ok


def test_fix_that_stops_importing_the_unit_is_rejected(tmp_path: Path) -> None:
    stub = "def bump(n):\n    return n + 1 if n <= 10 else n\n\n\n" + ORIGINAL.split("\n\n\n", 1)[1]
    r = mutation_guard(project(tmp_path, stub), V, {T: ORIGINAL})
    assert r.mutants > 0
    assert not r.inconclusive
    assert not r.ok
