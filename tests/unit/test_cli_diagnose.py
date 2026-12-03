import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from flaky_anything import diagnose as diagnose_mod
from flaky_anything import repro as repro_mod
from flaky_anything.cli import app
from flaky_anything.diagnose import Diagnosis, Replay
from flaky_anything.errors import FlakyAnythingError
from flaky_anything.knobs.order import explicit
from flaky_anything.knobs.registry import baseline_config
from flaky_anything.repro import Repro

V, P = "tests/test_o.py::test_victim", "tests/test_o.py::test_polluter"
MINIMAL = explicit(baseline_config([P, V]), [P, V])
REP = Replay(config_id="cfg1", nodeid=V, trial_ids=list("abcd"), failed_trial_ids=list("abcd"))
DIAG = Diagnosis(
    nodeid=V,
    category="order:victim",
    config_id="cfg1",
    measured_rate=1.0,
    signature_id="sig",
    necessary_knobs=["order"],
    minimal_config=MINIMAL,
    polluter=P,
    explanation=["order: as listed"],
    replay=REP,
)
UNCONTROLLED = Diagnosis(
    nodeid=V,
    category="uncontrolled",
    config_id="cfg1",
    measured_rate=0.25,
    signature_id=None,
    replay=REP.model_copy(update={"failed_trial_ids": ["a"]}),
)
RUN = CliRunner()
ENV = {"COLUMNS": "200"}


@pytest.fixture
def project(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    (tmp_path / "pyproject.toml").write_text("")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def fake_diagnose(monkeypatch: pytest.MonkeyPatch, d: Diagnosis) -> list[dict[str, Any]]:
    seen: list[dict[str, Any]] = []

    def diagnose(root: Path, nodeid: str, **kw: Any) -> Diagnosis:
        seen.append({"root": root, "nodeid": nodeid, **kw})
        return d

    monkeypatch.setattr(diagnose_mod, "diagnose", diagnose)
    monkeypatch.setattr(diagnose_mod, "load_diagnosis", lambda root, nodeid: d)
    return seen


def test_diagnose_prints_category_polluter_and_next_step(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = fake_diagnose(monkeypatch, DIAG)
    result = RUN.invoke(app, ["diagnose", V, "--replays", "4", "--jobs", "2"], env=ENV)
    assert result.exit_code == 0, result.output
    assert seen[0]["root"] == project.resolve()
    assert (seen[0]["nodeid"], seen[0]["replays"], seen[0]["jobs"]) == (V, 4, 2)
    out = result.output
    assert "order:victim" in out
    assert "failed 4/4" in out
    assert f"polluter: {P}" in out
    assert "needs order: as listed" in out
    assert f"Next: flaky-anything repro {V}" in out


def test_diagnose_json_and_uncontrolled(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_diagnose(monkeypatch, UNCONTROLLED)
    result = RUN.invoke(app, ["diagnose", V, "--json"])
    assert result.exit_code == 0
    assert json.loads(result.output)["category"] == "uncontrolled"
    text = RUN.invoke(app, ["diagnose", V], env=ENV).output
    assert "failed 1/4" in text
    assert "No reproducer" in text


def test_repro_prints_command_and_measured_rate(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_diagnose(monkeypatch, DIAG)
    calls: list[Any] = []

    def repro(config: Any, necessary: Any, root: Path, victim: str, **kw: Any) -> Repro:
        calls.append((config, necessary, kw["runs"]))
        failed = kw["runs"] if kw["runs"] == 20 else kw["runs"] - 1
        return Repro(command="pytest x", plain=True, config=config, runs=kw["runs"], failed=failed)

    monkeypatch.setattr(repro_mod, "repro", repro)
    ok = RUN.invoke(app, ["repro", V], env=ENV)
    assert ok.exit_code == 0, ok.output
    assert calls[0] == (MINIMAL, ["order"], 20)
    assert "pytest x" in ok.output
    assert "fails 20/20" in ok.output
    short = RUN.invoke(app, ["repro", V, "--check", "5", "--json"])
    assert short.exit_code == 1  # the printed command did not fail every run
    assert json.loads(short.output)["failed"] == 4


def test_repro_refuses_uncontrolled_and_bad_node_ids(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_diagnose(monkeypatch, UNCONTROLLED)
    with pytest.raises(FlakyAnythingError, match="no deterministic reproducer"):
        RUN.invoke(app, ["repro", V], catch_exceptions=False)
    with pytest.raises(FlakyAnythingError, match="not a test node id"):
        RUN.invoke(app, ["diagnose", "tests"], catch_exceptions=False)


def test_bracketed_node_ids_are_printed_verbatim(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Dogfood click: rich read `[test1- less]` as markup and dropped it from the command."""
    v = "tests/t.py::test_pager[test1- less]"
    fake_diagnose(monkeypatch, DIAG.model_copy(update={"nodeid": v, "polluter": f"{P}[x]"}))
    cmd = f"PYTHONHASHSEED=0 pytest -p no:randomly '{v}'"
    monkeypatch.setattr(
        repro_mod,
        "repro",
        lambda config, *a, **kw: Repro(command=cmd, plain=True, config=config, runs=20, failed=20),
    )
    out = RUN.invoke(app, ["diagnose", v], env=ENV).output
    assert v in out
    assert f"{P}[x]" in out
    assert cmd in RUN.invoke(app, ["repro", v], env=ENV).output
