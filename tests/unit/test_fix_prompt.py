"""render_prompt() and `fix --emit-prompt` on a tmp project (repro faked: no subprocesses)."""

import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from flaky_anything import diagnose as diagnose_mod
from flaky_anything import repro as repro_mod
from flaky_anything.cli import app
from flaky_anything.diagnose import Diagnosis, Replay
from flaky_anything.fix.context import build_context
from flaky_anything.fix.prompt import render_prompt
from flaky_anything.knobs.order import explicit
from flaky_anything.knobs.registry import baseline_config
from flaky_anything.repro import Repro

V, P = "tests/test_a.py::test_victim", "tests/test_a.py::test_polluter"
CFG = explicit(baseline_config([P, V]), [P, V])
REPRO = Repro(command=f"pytest -p no:randomly {P} {V}", plain=True, config=CFG, runs=5, failed=5)


def diag(category: str = "order:victim", minimal: bool = True) -> Diagnosis:
    return Diagnosis(
        nodeid=V,
        category=category,
        config_id=CFG.config_id,
        measured_rate=1.0,
        signature_id=None,
        necessary_knobs=["order"] if minimal else [],
        minimal_config=CFG if minimal else None,
        polluter=P if minimal else None,
        explanation=["order: test_polluter runs before test_victim"],
        replay=Replay(config_id="c", nodeid=V, trial_ids=["a"] * 10, failed_trial_ids=["a"] * 10),
    )


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "pyproject.toml").write_text("")
    (tmp_path / "app.py").write_text("CACHE = {}\n")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_a.py").write_text(
        "import app\n\ndef test_victim():\n    assert not app.CACHE\n\n"
        "def test_polluter():\n    app.CACHE[1] = 1\n"
    )
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_prompt_has_every_part(root: Path) -> None:
    text = render_prompt(build_context(root, diag(), REPRO))
    for part in (
        f"# Fix the flaky test `{V}`",
        "Root cause category: `order:victim`",
        "failed in 100% of 10 replays",
        "order: test_polluter runs before test_victim",
        "it failed 5/5 runs just now",
        REPRO.command,
        f"### Victim: `{V}`",
        f"### Polluter: `{P}`",
        "### `tests/test_a.py`",
        "### `app.py`",
        "Fix the **polluter**",
        "Never: delete or loosen assertions",
        '"touches_production_code": false',
    ):
        assert part in text, part


def test_uncontrolled_prompt_asks_for_no_fix(root: Path) -> None:
    text = render_prompt(build_context(root, diag("uncontrolled", minimal=False), None))
    assert "No deterministic reproducer exists" in text
    assert "Do not change any file" in text
    assert "new_content" not in text


def test_cli_emit_prompt_measures_the_repro(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[dict[str, Any]] = []

    def fake_repro(*args: Any, **kw: Any) -> Repro:
        seen.append(kw)
        return REPRO

    monkeypatch.setattr(diagnose_mod, "load_diagnosis", lambda r, n: diag())
    monkeypatch.setattr(repro_mod, "repro", fake_repro)
    out = CliRunner().invoke(app, ["fix", V, "--emit-prompt", "--check", "5", "--python", "py"])
    assert out.exit_code == 0, out.output
    assert seen[0]["runs"] == 5
    assert "it failed 5/5 runs just now" in out.output
    js = CliRunner().invoke(app, ["fix", V, "--emit-prompt", "--json", "--python", "py"])
    assert json.loads(js.output)["polluter"]["nodeid"] == P


def test_cli_fix_without_emit_prompt_is_not_implemented(root: Path) -> None:
    out = CliRunner().invoke(app, ["fix", V])
    assert out.exit_code == 2
    assert "--emit-prompt" in out.output
