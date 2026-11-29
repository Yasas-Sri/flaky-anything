"""build_context(): sources, imports and playbook for a diagnosis, on a tmp project."""

from pathlib import Path

import pytest

from flaky_anything.diagnose import Diagnosis, Replay
from flaky_anything.errors import FlakyAnythingError
from flaky_anything.fix.context import (
    build_context,
    imported_files,
    playbook_for,
    playbook_sections,
    snippet,
)
from flaky_anything.knobs.registry import baseline_config
from flaky_anything.repro import Repro

TEST = """import os
from app import cache
from . import helpers


def test_victim():
    assert cache.size() == 0


@pytest.mark.parametrize("x", [1])
def test_param(x):
    assert x


class TestC:
    def test_m(self):
        assert True


def test_polluter():
    cache.put(1)
"""
V, P = "tests/test_a.py::test_victim", "tests/test_a.py::test_polluter"


@pytest.fixture
def root(tmp_path: Path) -> Path:
    (tmp_path / "src/app").mkdir(parents=True)
    (tmp_path / "src/app/__init__.py").write_text("")
    (tmp_path / "src/app/cache.py").write_text("C = {}\n")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/__init__.py").write_text("")
    (tmp_path / "tests/helpers.py").write_text("H = 1\n")
    (tmp_path / "tests/conftest.py").write_text("# fixtures\n")
    (tmp_path / "tests/test_a.py").write_text(TEST)
    (tmp_path / ".venv/os").mkdir(parents=True)  # never counted, even if a name resolves there
    return tmp_path


def diagnosis(category: str, polluter: str | None = None) -> Diagnosis:
    return Diagnosis(
        nodeid=V,
        category=category,
        config_id="c",
        measured_rate=1.0,
        signature_id=None,
        necessary_knobs=["order"],
        polluter=polluter,
        explanation=["order: polluter first"],
        replay=Replay(config_id="c", nodeid=V, trial_ids=["a", "b"], failed_trial_ids=["a"]),
    )


def test_snippets_include_decorators_methods_and_params(root: Path) -> None:
    assert snippet(root, V).source == "def test_victim():\n    assert cache.size() == 0"
    param = snippet(root, "tests/test_a.py::test_param[1]").source
    assert param.startswith('@pytest.mark.parametrize("x", [1])\ndef test_param(x):')
    assert snippet(root, "tests/test_a.py::TestC::test_m").source.strip().startswith("def test_m")
    with pytest.raises(FlakyAnythingError):
        snippet(root, "tests/test_a.py::test_gone")


def test_imports_resolve_inside_the_project_only(root: Path) -> None:
    got = [p.relative_to(root).as_posix() for p in imported_files(root, root / "tests/test_a.py")]
    assert got == [
        "src/app/__init__.py",
        "src/app/cache.py",
        "tests/__init__.py",
        "tests/helpers.py",
    ]


def test_build_context(root: Path) -> None:
    cfg = baseline_config([P, V])
    r = Repro(command="pytest x", plain=True, config=cfg, runs=20, failed=20)
    ctx = build_context(root, diagnosis("order:victim", P), r)
    assert ctx.victim.nodeid == V
    assert ctx.polluter is not None
    assert ctx.polluter.source.startswith("def test_polluter")
    assert ctx.state_setter is None
    assert list(ctx.files) == [
        "tests/conftest.py",
        "tests/test_a.py",
        "src/app/__init__.py",
        "src/app/cache.py",
        "tests/__init__.py",
        "tests/helpers.py",
    ]
    assert ctx.replays == 2
    assert ctx.repro == r
    assert "Fix the **polluter**" in ctx.playbook
    assert "Never: delete or loosen assertions" in ctx.rules


@pytest.mark.parametrize(
    ("category", "heading"),
    [
        ("order:victim", "order:victim"),
        ("order:combined", "order:victim"),
        ("order:brittle", "order:brittle"),
        ("time:month_end", "time:<edge>"),
        ("time:ordinary", "time:<edge>"),
        ("tz", "time:<edge>"),
        ("seed:random", "seed:random"),
        ("seed:hash", "seed:hash"),
        ("combined", "combined"),
        ("uncontrolled", "uncontrolled"),
    ],
)
def test_every_category_has_a_playbook(category: str, heading: str) -> None:
    by_key = {h.split(" (")[0]: b for h, b in playbook_sections().items()}
    assert playbook_for(category) == by_key[heading]


def test_packaged_playbooks_match_the_docs() -> None:
    docs = Path(__file__).parents[2] / "docs/FIX_PLAYBOOKS.md"
    if not docs.is_file():
        pytest.skip("docs/ is a local-only kit")
    pkg = Path(__file__).parents[2] / "src/flaky_anything/fix/playbooks.md"
    assert pkg.read_text() == docs.read_text()
