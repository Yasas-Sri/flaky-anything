"""Static guard (hard rule 5): an AST diff of what a patch changes. Violations reject the fix;
flags are legal but loosening-shaped and go to the report for review. Semantic weakening the
AST can't see (mocking the unit under test, swapped-in weaker asserts) is the mutation guard's
job (fix/mutate.py)."""

import ast
from collections import Counter
from collections.abc import Iterable, Mapping
from pathlib import Path, PurePosixPath

from pydantic import BaseModel

from flaky_anything.errors import FlakyAnythingError
from flaky_anything.fix.backends import Patch

# Names whose new appearance means "the test may now not run, or run until it passes".
SKIPPY = {
    "skip",
    "skipif",
    "xfail",
    "importorskip",
    "skipTest",
    "expectedFailure",
    "flaky",
    "rerun",
    "reruns",
    "retry",
    "retries",
}
SKIP_ROOTS = {"pytest", "unittest", "mark"}  # pytest.mark.skip, unittest.skip, mark.xfail
EXITS = {"exit", "_exit", "abort"}
SWALLOWED = {"AssertionError", "Exception", "BaseException"}
HOOK_PREFIXES = (
    "pytest_collection",
    "pytest_runtest",
    "pytest_ignore_collect",
    "pytest_deselected",
)
CONFIG_FILES = {"pytest.ini", "pyproject.toml", "setup.cfg", "tox.ini"}
HUGE_TOLERANCE = 0.1
ORDER_BLIND = {"sorted", "set", "frozenset", "Counter"}
TRIES: tuple[type[ast.Try], ...] = tuple(
    getattr(ast, n) for n in ("Try", "TryStar") if hasattr(ast, n)
)  # TryStar: 3.11+
DEFS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)
Fn = ast.FunctionDef | ast.AsyncFunctionDef

SKIP, SWALLOW, SLEEP, HOOK, TIMEOUT, LOOP, MOCK = (
    "skip/xfail/flaky/rerun/exit",
    "try/except or raises/suppress around assertions",
    "sleep",
    "collection/runtest hook",
    "timeout",
    "loop",
    "setattr/patch",
)


class GuardResult(BaseModel):
    violations: list[str] = []
    flags: list[str] = []

    @property
    def ok(self) -> bool:
        return not self.violations


def is_test_file(path: str) -> bool:
    name = PurePosixPath(path).name
    return name == "conftest.py" or (
        name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py"))
    )


def _name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _root(node: ast.AST) -> str | None:
    while isinstance(node, ast.Attribute | ast.Call):
        node = node.value if isinstance(node, ast.Attribute) else node.func
    return node.id if isinstance(node, ast.Name) else None


def _call_name(node: ast.AST) -> str | None:
    return _name(node.func) if isinstance(node, ast.Call) else None


def _walk(node: ast.AST) -> Iterable[ast.AST]:
    """ast.walk that does not enter nested defs/lambdas (their bodies don't run here)."""
    todo = [node]
    while todo:
        n = todo.pop()
        yield n
        todo += [c for c in ast.iter_child_nodes(n) if not isinstance(c, DEFS)]


def _trivial(test: ast.expr) -> bool:
    """An assert test that cannot fail, or doesn't look at anything."""
    if isinstance(test, ast.Constant | ast.Tuple | ast.IfExp):
        return True
    if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.Or):
        return any(isinstance(v, ast.Constant) and v.value for v in test.values)
    if isinstance(test, ast.Compare) and len(test.ops) == 1:
        return ast.dump(test.left) == ast.dump(test.comparators[0]) or not _looks(test)
    return not _looks(test)


def _looks(test: ast.expr) -> bool:
    """Whether `test` reads anything at all (`assert 1 == 1` does not)."""
    looks = ast.Name | ast.Attribute | ast.Call | ast.Subscript
    return any(isinstance(n, looks) for n in ast.walk(test))


def _is_assertion(node: ast.AST) -> bool:
    """A non-trivial `assert`, or a call to assert*/assert_* with a non-constant argument."""
    if isinstance(node, ast.Assert):
        return not _trivial(node.test)
    name = _call_name(node)
    if name is None or not name.startswith("assert"):
        return False
    assert isinstance(node, ast.Call)
    args = [*node.args, *(k.value for k in node.keywords)]
    return not args or not all(isinstance(a, ast.Constant) for a in args)


def _stops(stmt: ast.stmt) -> bool:
    if isinstance(stmt, ast.Return | ast.Raise):
        return True
    return isinstance(stmt, ast.Expr) and _call_name(stmt.value) in EXITS | {"skip", "xfail"}


def _reachable(stmts: list[ast.stmt]) -> int:
    """Assertions that can run: stops at a top-level return/raise/exit/skip, skips nested
    defs, and takes only the live branch of a constant `if`/`while`."""
    n = 0
    for stmt in stmts:
        if _stops(stmt):
            break
        if isinstance(stmt, DEFS):
            continue
        if isinstance(stmt, ast.If | ast.While) and isinstance(stmt.test, ast.Constant):
            n += _reachable(stmt.body if stmt.test.value else stmt.orelse)
        elif isinstance(stmt, ast.If | ast.While | ast.For | ast.AsyncFor):
            n += _reachable(stmt.body) + _reachable(stmt.orelse)
        elif isinstance(stmt, ast.With | ast.AsyncWith):
            n += _reachable(stmt.body)
        elif isinstance(stmt, TRIES):
            n += _reachable(stmt.body) + _reachable(stmt.orelse) + _reachable(stmt.finalbody)
            n += sum(_reachable(h.body) for h in stmt.handlers)
        elif isinstance(stmt, ast.Match):
            n += sum(_reachable(c.body) for c in stmt.cases)
        else:
            n += sum(map(_is_assertion, _walk(stmt)))
    return n


def _has_assertions(stmts: list[ast.stmt]) -> bool:
    return any(_is_assertion(n) for s in stmts for n in ast.walk(s))


def _swallows(node: ast.AST) -> bool:
    if isinstance(node, TRIES):
        if any(isinstance(n, ast.Return) for s in node.finalbody for n in ast.walk(s)):
            return True  # `finally: return` discards any assertion error
        return bool(node.handlers) and _has_assertions(node.body)
    if isinstance(node, ast.With | ast.AsyncWith):
        for item in node.items:
            call = item.context_expr
            name = _call_name(call)
            if name == "suppress" or (
                name == "raises"
                and isinstance(call, ast.Call)
                and any(_name(a) in SWALLOWED for a in call.args)
            ):
                return _has_assertions(node.body)
    return False


def _shape(tree: ast.AST, test_file: bool) -> Counter[str]:
    """Counts of guard-relevant constructs. Non-test files: only pytest-rooted skips and
    collection hooks (a `retry` attribute in production code is fine)."""
    c: Counter[str] = Counter()
    for node in ast.walk(tree):
        name = _name(node)
        if (
            isinstance(node, ast.Attribute)
            and name in SKIPPY
            and (_root(node) in SKIP_ROOTS or name == "skipTest")
        ):
            c[SKIP] += 1
        if isinstance(node, Fn) and node.name.startswith(HOOK_PREFIXES):
            c[HOOK] += 1
        if not test_file:
            continue
        call = _call_name(node)
        if isinstance(node, ast.Name) and name in SKIPPY:
            c[SKIP] += 1  # `from pytest import skip`, `@flaky`
        if isinstance(node, ast.keyword) and node.arg in SKIPPY:
            c[SKIP] += 1  # reruns=3
        if isinstance(node, ast.Constant) and node.value in SKIPPY:
            c[SKIP] += 1  # add_marker("xfail")
        if isinstance(node, ast.Call) and call in EXITS:
            c[SKIP] += 1
        if call == "getattr" and isinstance(node, ast.Call) and node.args:
            c[SKIP] += _name(node.args[0]) in {"pytest", "unittest"}
        if _swallows(node):
            c[SWALLOW] += 1
        if call == "sleep" and isinstance(node, ast.Call):
            zero = [ast.dump(a) for a in node.args] == [ast.dump(ast.Constant(0))]
            c[SLEEP] += not zero  # asyncio.sleep(0) only yields to the loop
        if name == "timeout" or (isinstance(node, ast.keyword) and node.arg == "timeout"):
            c[TIMEOUT] += 1
        if isinstance(node, ast.For | ast.While | ast.AsyncFor):
            c[LOOP] += 1
        if call in ("setattr", "patch"):
            c[MOCK] += 1
    return c


def _tests(tree: ast.Module) -> dict[str, Fn]:
    out: dict[str, Fn] = {}
    for node in tree.body:
        if isinstance(node, Fn) and node.name.startswith("test"):
            out[node.name] = node
        elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
            for sub in node.body:
                if isinstance(sub, Fn) and sub.name.startswith("test"):
                    out[f"{node.name}.{sub.name}"] = sub
    return out


def _cases(fn: Fn) -> int:
    """Parametrize cases on `fn` (literal argvalue lists only)."""
    n = 0
    for d in fn.decorator_list:
        if _call_name(d) == "parametrize" and isinstance(d, ast.Call) and len(d.args) > 1:
            vals = d.args[1]
            n += len(vals.elts) if isinstance(vals, ast.List | ast.Tuple) else 0
    return n


def _kinds(fn: ast.AST) -> Counter[str]:
    c: Counter[str] = Counter()
    for node in ast.walk(fn):
        if not isinstance(node, ast.Assert):
            continue
        test = node.test
        calls = {_call_name(n) for n in ast.walk(test)}
        ops = test.ops if isinstance(test, ast.Compare) else []
        if "approx" in calls:
            c["approx"] += 1
        elif any(isinstance(op, ast.In | ast.NotIn) for op in ops):
            c["membership (in)"] += 1
        elif ops and calls & ORDER_BLIND:
            c["order-insensitive (sorted/set)"] += 1
        elif any(isinstance(op, ast.Eq | ast.NotEq | ast.Is | ast.IsNot) for op in ops):
            c["exact"] += 1
    return c


def _loose_approx(tree: ast.AST) -> int:
    n = 0
    for node in ast.walk(tree):
        if _call_name(node) == "approx" and isinstance(node, ast.Call):
            for kw in node.keywords:
                v = kw.value
                if kw.arg in ("rel", "abs"):
                    const = isinstance(v, ast.Constant) and isinstance(v.value, int | float)
                    n += not const or v.value >= HUGE_TOLERANCE  # type: ignore[attr-defined]
    return n


def _more(what: str, old: Counter[str], new: Counter[str]) -> str | None:
    return f"new {what} ({old[what]} -> {new[what]})" if new[what] > old[what] else None


def _diff_file(path: str, old_src: str | None, new_src: str, out: GuardResult) -> None:
    try:
        new = ast.parse(new_src)
    except SyntaxError as e:
        out.violations.append(f"{path}: does not parse ({e.msg}, line {e.lineno})")
        return
    try:
        old = ast.parse(old_src or "")
    except SyntaxError as e:
        raise FlakyAnythingError(
            f"{path}: the original does not parse", hint="fix the syntax error first"
        ) from e
    test_file = is_test_file(path)
    shape_old, shape_new = _shape(old, test_file), _shape(new, test_file)
    for what in (SKIP, SWALLOW, SLEEP, HOOK):
        if msg := _more(what, shape_old, shape_new):
            out.violations.append(f"{path}: {msg}")
    if not test_file:
        return
    if msg := _more(TIMEOUT, shape_old, shape_new):
        out.flags.append(f"{path}: {msg}")
    if _loose_approx(new) > _loose_approx(old):
        out.flags.append(f"{path}: approx with tolerance >= {HUGE_TOLERANCE} or non-constant")
    old_tests, new_tests = _tests(old), _tests(new)
    for name in sorted(old_tests.keys() - new_tests.keys()):
        out.violations.append(f"{path}::{name}: test deleted")
    for name in sorted(old_tests.keys() & new_tests.keys()):
        before, after = old_tests[name], new_tests[name]
        where = f"{path}::{name}"
        if (a := _reachable(after.body)) < (b := _reachable(before.body)):
            out.violations.append(f"{where}: reachable assertions dropped {b} -> {a}")
        if (a := _cases(after)) < (b := _cases(before)):
            out.violations.append(f"{where}: parametrize cases dropped {b} -> {a}")
        fn_old, fn_new = _shape(before, True), _shape(after, True)
        if msg := _more(SKIP, fn_old, fn_new):
            out.violations.append(f"{where}: {msg}")  # e.g. a skip moved onto this test
        for what in (LOOP, MOCK):
            if msg := _more(what, fn_old, fn_new):
                out.flags.append(f"{where}: {msg}")
        was, now = _kinds(before), _kinds(after)
        if now["exact"] < was["exact"]:
            out.flags.append(f"{where}: exact comparisons {was['exact']} -> {now['exact']}")
        for kind in ("approx", "membership (in)", "order-insensitive (sorted/set)"):
            if now[kind] > was[kind]:
                out.flags.append(f"{where}: {kind} comparisons {was[kind]} -> {now[kind]}")


def static_guard(old: Mapping[str, str | None], new: Mapping[str, str]) -> GuardResult:
    """`old[path]` is the file before the patch (None: new file); `new[path]` after it."""
    out = GuardResult()
    for path in sorted(new):
        if PurePosixPath(path).name in CONFIG_FILES:
            out.violations.append(f"{path}: test configuration may not be changed by a fix")
        elif path.endswith(".py"):
            _diff_file(path, old.get(path), new[path], out)
    return out


def check_patch(project_root: Path, patch: Patch) -> GuardResult:
    old = {
        c.path: (f.read_text() if (f := project_root / c.path).is_file() else None)
        for c in patch.files
    }
    return static_guard(old, {c.path: c.new_content for c in patch.files})
