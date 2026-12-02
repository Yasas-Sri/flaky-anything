"""fix/apply.py against real git repos in tmp_path."""

import subprocess
from pathlib import Path

import pytest

from flaky_anything.errors import FlakyAnythingError
from flaky_anything.fix.apply import (
    apply_patch,
    create_worktree,
    patch_diff,
    remove_worktree,
    worktree_path,
)
from flaky_anything.fix.backends import FileChange, Patch


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout


@pytest.fixture(autouse=True)
def isolated_git(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for k in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{k}_NAME", "t")
        monkeypatch.setenv(f"GIT_{k}_EMAIL", "t@example.invalid")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """repo/ with the project in repo/proj/ (project root below the repo root)."""
    r = tmp_path / "repo"
    (r / "proj/tests").mkdir(parents=True)
    (r / "proj/app.py").write_text("X = 1\n")
    (r / "proj/tests/test_a.py").write_text("def test_a(): pass\n")
    git(r, "init", "-q")
    git(r, "add", "-A")
    git(r, "commit", "-qm", "init")
    return r


def patch(*files: tuple[str, str]) -> Patch:
    return Patch(
        files=[FileChange(path=p, new_content=c) for p, c in files],
        explanation="e",
        touches_production_code=False,
    )


def test_patch_lands_in_the_worktree_only(repo: Path) -> None:
    proj = repo / "proj"
    (proj / "app.py").write_text("X = 2\n")  # uncommitted user change: carried over
    status_before = git(repo, "status", "--porcelain")
    wt = create_worktree(proj, "f1")
    assert wt == worktree_path(proj.resolve(), "f1") / "proj"
    assert (wt / "app.py").read_text() == "X = 2\n"

    apply_patch(wt, patch(("app.py", "X = 3\n"), ("tests/conftest.py", "# new\n")))
    assert (wt / "app.py").read_text() == "X = 3\n"
    assert (proj / "app.py").read_text() == "X = 2\n"  # user's tree untouched
    assert not (proj / "tests/conftest.py").exists()
    assert git(repo, "status", "--porcelain") == status_before  # state dir self-ignored
    assert git(repo, "stash", "list") == ""

    (wt / "__pycache__").mkdir()
    (wt / "__pycache__/x.pyc").write_bytes(b"\0")  # a trial byproduct, not in the diff
    diff = patch_diff(wt, ["app.py", "tests/conftest.py"])
    assert "pycache" not in diff
    assert "-X = 2\n+X = 3" in diff
    assert "+++ b/proj/tests/conftest.py" in diff
    remove_worktree(proj, "f1")
    assert not worktree_path(proj.resolve(), "f1").exists()
    assert str(worktree_path(proj.resolve(), "f1")) not in git(repo, "worktree", "list")


def test_recreate_starts_clean(repo: Path) -> None:
    wt = create_worktree(repo / "proj", "f1")
    apply_patch(wt, patch(("app.py", "X = 9\n")))
    wt = create_worktree(repo / "proj", "f1")
    assert (wt / "app.py").read_text() == "X = 1\n"
    assert patch_diff(wt, ["app.py"]) == ""


def test_symlink_escape_is_refused(repo: Path, tmp_path: Path) -> None:
    (tmp_path / "outside").mkdir()
    (repo / "proj/link").symlink_to(tmp_path / "outside")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "link")
    wt = create_worktree(repo / "proj", "f1")
    with pytest.raises(FlakyAnythingError, match="escapes"):
        apply_patch(wt, patch(("link/evil.py", "x\n")))
    assert not (tmp_path / "outside/evil.py").exists()


def test_not_a_git_repo(tmp_path: Path) -> None:
    (tmp_path / "plain").mkdir()
    with pytest.raises(FlakyAnythingError, match="not inside a git repository"):
        create_worktree(tmp_path / "plain", "f1")
