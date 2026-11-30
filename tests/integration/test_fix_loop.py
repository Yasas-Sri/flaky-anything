"""fix_loop() with a stub backend in a real git repo: accept, reject + feed back, give up."""

import json
import subprocess
from pathlib import Path

import pytest

from flaky_anything.diagnose import Diagnosis, Replay
from flaky_anything.errors import FlakyAnythingError
from flaky_anything.fix.loop import feedback, fix_loop
from flaky_anything.knobs.order import explicit
from flaky_anything.knobs.registry import baseline_config

FLAKY = """\
STATE = {}


def test_victim():
    assert "dirty" not in STATE


def test_polluter():
    STATE["dirty"] = True
"""
GOOD = FLAKY + "    STATE.clear()\n"
WEAK = FLAKY.replace('    assert "dirty" not in STATE\n', "    pass\n")
F, V, P = "test_v.py", "test_v.py::test_victim", "test_v.py::test_polluter"


def reply(source: str) -> str:
    patch = {"files": [{"path": F, "new_content": source}], "explanation": "e"}
    return "```json\n" + json.dumps({**patch, "touches_production_code": False}) + "\n```"


class Stub:
    name = "stub"

    def __init__(self, *replies: str) -> None:
        self.replies, self.prompts = list(replies), []  # type: ignore[var-annotated]

    def complete(self, prompt: str) -> str:
        self.prompts.append(prompt)
        return self.replies.pop(0)


@pytest.fixture
def repo(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for k in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{k}_NAME", "t")
        monkeypatch.setenv(f"GIT_{k}_EMAIL", "t@example.invalid")
    r = tmp_path / "repo"
    r.mkdir()
    (r / F).write_text(FLAKY)
    for args in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "init"]):
        subprocess.run(["git", *args], cwd=r, check=True, capture_output=True)
    return r


def diagnosis() -> Diagnosis:
    cfg = explicit(baseline_config([P, V]), [P, V])
    return Diagnosis(
        nodeid=V,
        category="order:victim",
        config_id=cfg.config_id,
        measured_rate=1.0,
        signature_id=None,
        necessary_knobs=["order"],
        minimal_config=cfg,
        polluter=P,
        replay=Replay(config_id=cfg.config_id, nodeid=V, trial_ids=["x"], failed_trial_ids=["x"]),
    )


def test_good_fix_is_accepted_first_try(repo: Path) -> None:
    out = fix_loop(repo, diagnosis(), Stub(reply(GOOD)), runs=3)
    assert out.ok
    [a] = out.attempts
    assert a.verification is not None
    assert a.verification.passed
    assert any("mutation guard inconclusive" in f for f in a.flags)  # test imports no module
    assert out.worktree is not None
    assert (out.worktree / F).read_text() == GOOD
    assert (repo / F).read_text() == FLAKY  # the user's tree is untouched


def test_rejections_are_fed_back_until_a_good_fix(repo: Path) -> None:
    stub = Stub("no json here", reply(WEAK), reply(GOOD))
    out = fix_loop(repo, diagnosis(), stub, runs=3)
    assert out.ok
    assert [bool(a.rejected) for a in out.attempts] == [True, True, False]
    assert "no JSON object" in out.attempts[0].rejected[0]
    assert any("assertions dropped" in r for r in out.attempts[1].rejected)
    assert "## Attempt 1 was rejected" not in stub.prompts[0]
    assert "## Attempt 2 was rejected" in stub.prompts[2]
    assert "assertions dropped" in stub.prompts[2]


def test_unfixed_patch_fails_at_the_reproducer_and_gives_up(repo: Path) -> None:
    out = fix_loop(repo, diagnosis(), Stub(reply(FLAKY)), attempts=1, runs=3)
    assert not out.ok
    [a] = out.attempts
    assert any("reproducer still fails" in r for r in a.rejected)


def test_uncontrolled_has_nothing_to_fix(repo: Path) -> None:
    d = diagnosis().model_copy(update={"minimal_config": None, "category": "uncontrolled"})
    with pytest.raises(FlakyAnythingError, match="no reproducer"):
        fix_loop(repo, d, Stub())


def test_feedback_without_rejections_is_the_prompt() -> None:
    assert feedback("P", []) == "P"
