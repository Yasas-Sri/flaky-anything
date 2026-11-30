"""Mutation guard (ARCHITECTURE.md §Mutation guard details): seeded AST mutants of the project
modules a test imports. A fixed test must kill every mutant the original killed."""

import ast
import hashlib
import random
from collections.abc import Iterator
from pathlib import Path

from pydantic import BaseModel

from flaky_anything.fix.context import imported_files
from flaky_anything.fix.guards import is_test_file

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
