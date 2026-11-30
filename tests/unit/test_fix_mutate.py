"""Mutant generation: each operator, seeded sampling, target selection (pure AST, no runs)."""

import ast
from pathlib import Path

import pytest

from flaky_anything.fix.mutate import MAX_MUTANTS, Mutant, mutants, target_modules

APP = '''"""Billing."""


def next_month(m):
    if m == 12:
        return 1
    return m + 1


def ok(a, b):
    return a and b
'''


@pytest.fixture
def root(tmp_path: Path) -> Path:
    (tmp_path / "app.py").write_text(APP)
    return tmp_path


def by_op(ms: list[Mutant]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for m in ms:
        out.setdefault(m.operator, []).append(m.source)
    return out


def test_every_operator_produces_its_mutation(root: Path) -> None:
    ms = mutants(root, ["app.py"], limit=1000)
    ops = by_op(ms)
    assert set(ops) == {
        "flip-compare",
        "negate-if",
        "const+1",
        "const-1",
        "return-none",
        "swap-boolop",
    }
    assert any("if m != 12:" in s for s in ops["flip-compare"])
    assert any("if not m == 12:" in s for s in ops["negate-if"])
    assert any("return a or b" in s for s in ops["swap-boolop"])
    assert any("return None\n    return m + 1" in s for s in ops["return-none"])
    assert any("return m + 2" in s for s in ops["const+1"])
    assert any("if m == 11:" in s for s in ops["const-1"])
    # 1 compare + 1 if + 1 boolop + 3 returns + 3 ints x2
    assert len(ms) == 12
    for m in ms:
        ast.parse(m.source)
        assert m.source != ast.unparse(ast.parse(APP)) + "\n"
        assert m.path == "app.py"
        assert m.line > 0
    assert len({m.id for m in ms}) == len(ms)


def test_sampling_is_seeded_capped_and_ordered(root: Path) -> None:
    big = "def f(x):\n" + "".join(f"    if x < {i}:\n        return {i}\n" for i in range(40))
    (root / "big.py").write_text(big)
    a = mutants(root, ["big.py", "app.py"], seed=1)
    assert len(a) == MAX_MUTANTS
    assert a == mutants(root, ["big.py", "app.py"], seed=1)
    assert [m.id for m in a] != [m.id for m in mutants(root, ["big.py", "app.py"], seed=2)]
    order = {"big.py": 0, "app.py": 1}
    keys = [(order[m.path], m.line) for m in a]
    assert keys == sorted(keys)


def test_no_sites_no_mutants(root: Path) -> None:
    (root / "empty.py").write_text('"""Only a docstring."""\nNAME = "x"\n')
    assert mutants(root, ["empty.py"]) == []


def test_targets_are_project_modules_not_test_code(tmp_path: Path) -> None:
    (tmp_path / "src/pkg").mkdir(parents=True)
    (tmp_path / "src/pkg/__init__.py").write_text("")
    (tmp_path / "src/pkg/core.py").write_text("X = 1\n")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/__init__.py").write_text("")
    (tmp_path / "tests/helpers.py").write_text("H = 1\n")
    test = tmp_path / "tests/test_x.py"
    test.write_text("import os\nfrom pkg import core\nfrom tests import helpers\n")
    assert target_modules(tmp_path, test) == ["src/pkg/__init__.py", "src/pkg/core.py"]
