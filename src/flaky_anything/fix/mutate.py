"""Mutation guard (ARCHITECTURE.md §Mutation guard details): seeded AST mutants of the project
modules a test imports. A fixed test must kill every mutant the original killed."""

import ast
import hashlib
import random
import shutil
import sys
from collections.abc import Iterator, Mapping
from pathlib import Path, PurePosixPath

from pydantic import BaseModel

from flaky_anything.config import TrialConfig
from flaky_anything.errors import FlakyAnythingError
from flaky_anything.fix.context import imported_files
from flaky_anything.fix.guards import is_test_file
from flaky_anything.hunt import FAILING
from flaky_anything.knobs.registry import baseline_config
from flaky_anything.runner import STATE_DIR, run_trial

MAX_MUTANTS = 30
TEST_DIRS = {"tests", "test", "testing"}
FLIP: dict[type[ast.cmpop], type[ast.cmpop]] = {
    ast.Lt: ast.GtE,
    ast.GtE: ast.Lt,
    ast.Gt: ast.LtE,
    ast.LtE: ast.Gt,
    ast.Eq: ast.NotEq,
    ast.NotEq: ast.Eq,
    ast.In: ast.NotIn,
    ast.NotIn: ast.In,
    ast.Is: ast.IsNot,
    ast.IsNot: ast.Is,
}


class Mutant(BaseModel):
    id: str
    path: str  # relative to the project root
    line: int
    operator: str  # flip-compare | negate-if | const+1 | const-1 | return-none | swap-boolop
    source: str  # the whole mutated file


def target_modules(project_root: Path, test_file: Path) -> list[str]:
    """Project files imported by `test_file`, minus test code (test dirs, test_*.py,
    conftest). Paths relative to the project root."""
    root = project_root.resolve()
    rels = [p.relative_to(root) for p in imported_files(root, test_file.resolve())]
    return [
        r.as_posix()
        for r in rels
        if not is_test_file(r.as_posix()) and not TEST_DIRS & set(r.parts[:-1])
    ]


# A site = (operator, how to mutate the k-th matching node of a fresh parse).
Site = tuple[str, int, int]  # operator, index of the node in ast.walk order, sub-index


def _sites(tree: ast.AST) -> Iterator[Site]:
    for i, node in enumerate(ast.walk(tree)):
        if isinstance(node, ast.Compare):
            for k, op in enumerate(node.ops):
                if type(op) in FLIP:
                    yield "flip-compare", i, k
        elif isinstance(node, ast.If):
            yield "negate-if", i, 0
        elif isinstance(node, ast.BoolOp):
            yield "swap-boolop", i, 0
        elif isinstance(node, ast.Return) and not (
            node.value is None
            or (isinstance(node.value, ast.Constant) and node.value.value is None)
        ):
            yield "return-none", i, 0
        elif (
            isinstance(node, ast.Constant)
            and isinstance(node.value, int)
            and not isinstance(node.value, bool)
        ):
            yield "const+1", i, 0
            yield "const-1", i, 0


def _apply(node: ast.AST, operator: str, k: int) -> None:
    if isinstance(node, ast.Compare):
        node.ops[k] = FLIP[type(node.ops[k])]()
    elif isinstance(node, ast.If):
        node.test = ast.UnaryOp(ast.Not(), node.test)
    elif isinstance(node, ast.BoolOp):
        node.op = ast.Or() if isinstance(node.op, ast.And) else ast.And()
    elif isinstance(node, ast.Return):
        node.value = ast.Constant(None)
    elif isinstance(node, ast.Constant) and isinstance(node.value, int):
        node.value += 1 if operator == "const+1" else -1


def mutants(
    project_root: Path, paths: list[str], seed: int = 0, limit: int = MAX_MUTANTS
) -> list[Mutant]:
    """Up to `limit` mutants over `paths`, sampled with `random.Random(seed)` from every site,
    returned in file/line order. Same files + seed -> same mutants."""
    sites = []
    sources = {}
    for path in paths:
        sources[path] = (project_root / path).read_text()
        sites += [(path, s) for s in _sites(ast.parse(sources[path]))]
    chosen = sorted(random.Random(seed).sample(range(len(sites)), min(limit, len(sites))))
    out = []
    for idx in chosen:
        path, (operator, i, k) = sites[idx]
        tree = ast.parse(sources[path])
        node = next(n for j, n in enumerate(ast.walk(tree)) if j == i)
        line = getattr(node, "lineno", 0)
        _apply(node, operator, k)
        source = ast.unparse(ast.fix_missing_locations(tree)) + "\n"
        mid = hashlib.sha256(f"{path}:{i}:{k}:{operator}".encode()).hexdigest()[:12]
        out.append(Mutant(id=mid, path=path, line=line, operator=operator, source=source))
    return sorted(out, key=lambda m: (paths.index(m.path), m.line))


SCRATCH = "mutation"
MIN_TIMEOUT_S = 10.0


class MutationReport(BaseModel):
    mutants: int
    killed_original: list[str]  # mutant ids
    killed_fixed: list[str]

    @property
    def survived(self) -> list[str]:
        """Killed by the original test but not by the fixed one: the fix weakened it."""
        return sorted(set(self.killed_original) - set(self.killed_fixed))

    @property
    def inconclusive(self) -> bool:
        return not self.killed_original

    @property
    def ok(self) -> bool:
        return not self.survived


def _passes(project: Path, nodeid: str, python: str, timeout_s: float) -> tuple[bool, float]:
    res = run_trial(baseline_config([nodeid], timeout_s=timeout_s), project, python)
    ok = res.status == "ok" and any(
        r.nodeid == nodeid and r.outcome not in FAILING for r in res.results
    )
    return ok, res.duration


def _write(target: Path, source: str) -> None:
    target.write_text(source)
    # same size + same mtime second would reuse the previous mutant's bytecode
    shutil.rmtree(target.parent / "__pycache__", ignore_errors=True)


def _killed(project: Path, nodeid: str, ms: list[Mutant], python: str) -> list[str]:
    ok, duration = _passes(project, nodeid, python, TrialConfig.model_fields["timeout_s"].default)
    if not ok:  # control: a test failing anyway kills nothing
        return []
    timeout_s = max(MIN_TIMEOUT_S, 10 * duration)  # a mutant that loops forever
    out = []
    for m in ms:
        target = project / m.path
        clean = target.read_text()
        _write(target, m.source)
        try:
            if not _passes(project, nodeid, python, timeout_s)[0]:
                out.append(m.id)
        finally:
            _write(target, clean)
    return out


def mutation_guard(
    project: Path,
    nodeid: str,
    originals: Mapping[str, str | None],
    seed: int = 0,
    limit: int = MAX_MUTANTS,
    python: str = sys.executable,
) -> MutationReport:
    """`project` is the patched worktree project; `originals` maps each patched test file to
    its pre-patch content (None = new file). Both tests run under the baseline config against
    the same mutants (of the patched production code) in scratch copies under
    `.flaky-anything/mutation/`, removed afterwards."""
    # ponytail: if the project is installed editable (src layout), imports may resolve to the
    # user's tree, not the scratch copy; mutants then die nowhere -> "inconclusive", never a pass
    project = project.resolve()
    state = project / STATE_DIR
    scratch = state / SCRATCH
    shutil.rmtree(scratch, ignore_errors=True)
    state.mkdir(exist_ok=True)
    (state / ".gitignore").write_text("*\n")  # keep scratch out of the worktree's patch diff
    skip = shutil.ignore_patterns(STATE_DIR, ".git", "__pycache__", ".venv")
    fixed, original = scratch / "fixed", scratch / "original"
    try:
        shutil.copytree(project, fixed, ignore=skip)
        shutil.copytree(project, original, ignore=skip)
        for path, content in originals.items():
            dst = (original / path).resolve()
            if not dst.is_relative_to(original.resolve()):
                raise FlakyAnythingError(f"patch path escapes the project: {path}")
            if is_test_file(path) or TEST_DIRS & set(PurePosixPath(path).parts[:-1]):
                if content is None:
                    dst.unlink(missing_ok=True)
                else:
                    dst.write_text(content)
        # both tests' imports: a fix that stops importing the unit must not dodge the mutants
        test = nodeid.split("::")[0]
        paths = target_modules(original, original / test) if (original / test).exists() else []
        paths += [p for p in target_modules(fixed, fixed / test) if p not in paths]
        ms = mutants(fixed, paths, seed, limit)
        killed_original = _killed(original, nodeid, ms, python)
        killed_fixed = _killed(fixed, nodeid, ms, python)
        # a flaky victim can fail by chance: a survivor counts only if the original kills it twice
        again = [m for m in ms if m.id in set(killed_original) - set(killed_fixed)]
        confirmed = set(_killed(original, nodeid, again, python)) if again else set()
        killed_original = [k for k in killed_original if k in killed_fixed or k in confirmed]
        return MutationReport(
            mutants=len(ms), killed_original=killed_original, killed_fixed=killed_fixed
        )
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
