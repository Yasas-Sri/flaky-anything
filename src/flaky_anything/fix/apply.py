"""Apply a fix patch in a git worktree under .flaky-anything/worktrees/ (hard rule 6: the
user's working tree is never touched here)."""

import shutil
import subprocess
from pathlib import Path

from flaky_anything.errors import FlakyAnythingError
from flaky_anything.fix.backends import Patch
from flaky_anything.runner import STATE_DIR

WORKTREES = "worktrees"


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    if proc.returncode:
        raise FlakyAnythingError(f"git {' '.join(args)} failed", hint=proc.stderr.strip()[:500])
    return proc.stdout.strip()


def repo_root(project_root: Path) -> Path:
    try:
        return Path(_git(project_root, "rev-parse", "--show-toplevel")).resolve()
    except (FlakyAnythingError, FileNotFoundError) as e:
        raise FlakyAnythingError(
            f"{project_root} is not inside a git repository",
            hint="fix works in a git worktree; run `git init` and commit, or use --emit-prompt",
        ) from e


def worktree_path(project_root: Path, fix_id: str) -> Path:
    return project_root / STATE_DIR / WORKTREES / fix_id


def create_worktree(project_root: Path, fix_id: str) -> Path:
    """Fresh detached worktree of the user's current tracked state (HEAD + uncommitted
    changes via `git stash create`, which leaves the working tree and index alone).
    Returns the project root inside it."""
    # ponytail: untracked files are not carried over; copy them if a fix ever needs one
    root = project_root.resolve()
    top = repo_root(root)
    path = worktree_path(root, fix_id)
    remove_worktree(root, fix_id)
    state = root / STATE_DIR
    state.mkdir(exist_ok=True)
    if not (state / ".gitignore").exists():  # keep our state (worktrees too) out of git status
        (state / ".gitignore").write_text("*\n")
    base = _git(top, "stash", "create") or "HEAD"
    _git(top, "worktree", "add", "--detach", str(path), base)
    wt_project = path / root.relative_to(top)
    (wt_project / STATE_DIR).mkdir(exist_ok=True)  # trials run in the worktree store there;
    (wt_project / STATE_DIR / ".gitignore").write_text("*\n")  # keep it out of git status
    return wt_project


def apply_patch(worktree_project: Path, patch: Patch) -> list[Path]:
    """Write every file of `patch` under `worktree_project`; refuses paths that resolve
    outside it (e.g. through a symlink)."""
    base = worktree_project.resolve()
    written = []
    for change in patch.files:
        target = (base / change.path).resolve()
        if not target.is_relative_to(base):
            raise FlakyAnythingError(f"patch path escapes the project: {change.path}")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(change.new_content)
        written.append(target)
    return written


def patch_diff(worktree_project: Path, paths: list[str]) -> str:
    """Unified diff of `paths` (the patch's files, new ones included) in the worktree, with
    paths relative to the repo root (applies with `git apply` from there). Only these paths:
    trials leave __pycache__/.pytest_cache behind, which a repo may not ignore."""
    if not paths:
        return ""
    _git(worktree_project, "add", "--", *paths)
    out = _git(worktree_project, "diff", "--cached", "--no-color", "--no-ext-diff", "--", *paths)
    return out + "\n" if out else ""


def apply_to_working_tree(project_root: Path, patch_file: Path) -> None:
    """`git apply` a saved fix patch from the repo root: the one place the user's working tree
    is changed (hard rule 6), only after verification. Never commits."""
    top = repo_root(project_root)
    _git(top, "apply", "--check", str(patch_file.resolve()))  # all or nothing
    _git(top, "apply", str(patch_file.resolve()))


def remove_worktree(project_root: Path, fix_id: str) -> None:
    path = worktree_path(project_root.resolve(), fix_id)
    if path.exists():
        _git(repo_root(project_root), "worktree", "remove", "--force", str(path))
    shutil.rmtree(path, ignore_errors=True)
    _git(repo_root(project_root), "worktree", "prune")
