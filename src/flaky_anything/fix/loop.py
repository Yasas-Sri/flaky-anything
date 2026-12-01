"""The fix loop (ARCHITECTURE.md §Fix): backend -> patch -> static guard -> apply in a fresh
worktree -> mutation guard -> verify (repro + perturbed runs). A rejection is fed back to the
backend as a short structured message; at most `attempts` tries."""

import hashlib
import sys
from pathlib import Path

from pydantic import BaseModel

from flaky_anything.diagnose import Diagnosis, load_diagnosis
from flaky_anything.errors import FlakyAnythingError
from flaky_anything.fix.apply import (
    apply_patch,
    apply_to_working_tree,
    create_worktree,
    patch_diff,
    remove_worktree,
)
from flaky_anything.fix.backends import Backend, Patch, parse_patch
from flaky_anything.fix.context import build_context
from flaky_anything.fix.guards import check_patch
from flaky_anything.fix.mutate import MAX_MUTANTS, MutationReport, mutation_guard
from flaky_anything.fix.prompt import render_prompt
from flaky_anything.runner import STATE_DIR
from flaky_anything.verify import Verification, verify_diagnosis

ATTEMPTS = 3
FIXES = "fixes"
VERIFY_RUNS = 200


class Attempt(BaseModel):
    n: int
    patch: Patch | None  # None when the reply did not parse
    rejected: list[str]  # why, as fed back to the backend; [] = accepted
    flags: list[str] = []  # static-guard loosenings + "mutation guard inconclusive"
    mutation: MutationReport | None = None
    verification: Verification | None = None


class FixOutcome(BaseModel):
    nodeid: str
    fix_id: str
    worktree: Path | None  # project root inside the last worktree created
    attempts: list[Attempt]

    patch_file: Path | None = None  # .flaky-anything/fixes/<fix_id>.patch, once saved
    applied: bool = False

    @property
    def ok(self) -> bool:
        return bool(self.attempts) and not self.attempts[-1].rejected


def fix_id(nodeid: str) -> str:
    return hashlib.sha256(nodeid.encode()).hexdigest()[:12]


def feedback(prompt: str, rejected: list[Attempt]) -> str:
    """The original prompt plus every earlier rejection, newest last."""
    parts = [prompt]
    for a in rejected:
        parts += [f"\n## Attempt {a.n} was rejected\n", *(f"- {r}" for r in a.rejected)]
    if rejected:
        parts.append("\nReturn a new, complete patch in the same JSON format that fixes these.")
    return "\n".join(parts)


def _try(
    root: Path, d: Diagnosis, patch: Patch, fid: str, n: int, runs: int, mutants: int, python: str
) -> tuple[Attempt, Path | None]:
    static = check_patch(root, patch)
    if not static.ok:
        return Attempt(n=n, patch=patch, rejected=static.violations), None
    originals = {
        c.path: (f.read_text() if (f := root / c.path).is_file() else None) for c in patch.files
    }
    wt = create_worktree(root, fid)
    apply_patch(wt, patch)
    a = Attempt(n=n, patch=patch, rejected=[], flags=list(static.flags))
    a.mutation = mutation_guard(wt, d.nodeid, originals, limit=mutants, python=python)
    if a.mutation.inconclusive:
        a.flags.append("mutation guard inconclusive: the original test kills no mutant")
    if not a.mutation.ok:
        a.rejected.append(
            f"mutation guard: the fixed test no longer catches {len(a.mutation.survived)} "
            f"bug(s) the original test caught (mutants {', '.join(a.mutation.survived)}); "
            "the fix weakened the test"
        )
        return a, wt
    a.verification = v = verify_diagnosis(wt, d, runs=runs, python=python)
    if v.repro_failures:
        a.rejected.append(
            f"the reproducer still fails {v.repro_failures}/{v.repro_runs}: "
            f"{v.failing_config.model_dump_json() if v.failing_config else ''}"
        )
    elif not v.passed:
        a.rejected.append(
            f"verify: {v.failures} failure(s) in {v.runs} perturbed runs; failing config "
            f"{v.failing_config.model_dump_json() if v.failing_config else ''}"
        )
    return a, wt


def fix_loop(
    root: Path,
    d: Diagnosis,
    backend: Backend,
    attempts: int = ATTEMPTS,
    runs: int = VERIFY_RUNS,
    mutants: int = MAX_MUTANTS,
    python: str = sys.executable,
) -> FixOutcome:
    """Up to `attempts` patches from `backend` until one passes every check. Each attempt gets
    a fresh worktree; the last one is left in place (the user's tree is never touched)."""
    if d.minimal_config is None:
        raise FlakyAnythingError(
            f"{d.nodeid} is {d.category}: no reproducer, so no fix can be verified",
            hint="see the playbook's 'uncontrolled' section; fix by hand or rerun diagnose",
        )
    # ponytail: the prompt's repro section is left out (no re-check here); the backend still
    # gets the diagnosis, the minimal config and the playbook
    prompt = render_prompt(build_context(root, d, None))
    fid, done = fix_id(d.nodeid), list[Attempt]()
    wt: Path | None = None
    for n in range(1, attempts + 1):
        reply = backend.complete(feedback(prompt, done))
        try:
            patch = parse_patch(reply)
        except FlakyAnythingError as e:
            done.append(Attempt(n=n, patch=None, rejected=[e.message]))
            continue
        a, new_wt = _try(root, d, patch, fid, n, runs, mutants, python)
        wt = new_wt or wt
        done.append(a)
        if not a.rejected:
            break
    return FixOutcome(nodeid=d.nodeid, fix_id=fid, worktree=wt, attempts=done)


def run_fix(
    root: Path,
    nodeid: str,
    backend: Backend,
    apply: bool = False,
    attempts: int = ATTEMPTS,
    runs: int = VERIFY_RUNS,
    mutants: int = MAX_MUTANTS,
    python: str = sys.executable,
) -> FixOutcome:
    """The `fix` command: loop, then on success save `fixes/<id>.patch` (worktree diff) and
    drop the worktree; `apply` then `git apply`s it to the working tree. The outcome is saved
    as `fixes/<id>.json` either way (report reads it); a failed worktree is kept to inspect."""
    out = fix_loop(root, load_diagnosis(root, nodeid), backend, attempts, runs, mutants, python)
    fixes = root / STATE_DIR / FIXES
    fixes.mkdir(parents=True, exist_ok=True)
    last = out.attempts[-1].patch if out.attempts else None
    if out.ok and out.worktree is not None and last is not None:
        out.patch_file = fixes / f"{out.fix_id}.patch"
        out.patch_file.write_text(patch_diff(out.worktree, [c.path for c in last.files]))
        remove_worktree(root, out.fix_id)
        out.worktree = None
        if apply:
            apply_to_working_tree(root, out.patch_file)
            out.applied = True
    (fixes / f"{out.fix_id}.json").write_text(out.model_dump_json(indent=2))
    return out
