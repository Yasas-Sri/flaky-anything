"""Everything the fix agent gets: diagnosis, reproducer, sources, playbook, rules
(FIX_PLAYBOOKS.md, packaged as playbooks.md)."""

import ast
import re
from importlib.resources import files
from pathlib import Path

from pydantic import BaseModel

from flaky_anything.diagnose import Diagnosis
from flaky_anything.errors import FlakyAnythingError
from flaky_anything.repro import Repro

UNIVERSAL = "Universal rules"


class Snippet(BaseModel):
    nodeid: str
    path: str  # relative to the project root
    source: str  # the test function (with decorators), or its class method


class FixContext(BaseModel):
    nodeid: str
    category: str
    necessary_knobs: list[str]
    explanation: list[str]
    measured_rate: float  # diagnosis replay fail rate of the diagnosed config
    replays: int
    repro: Repro | None  # None when uncontrolled
    victim: Snippet
    polluter: Snippet | None
    state_setter: Snippet | None
    files: dict[str, str]  # path -> full text: involved test files, their conftests, imports
    playbook: str
    rules: str


def playbook_sections() -> dict[str, str]:
    """Heading -> body of every `## ` section of playbooks.md."""
    text = files("flaky_anything.fix").joinpath("playbooks.md").read_text()
    parts = re.split(r"^## (.+)$", text, flags=re.M)[1:]
    return {h.strip(): b.strip() for h, b in zip(parts[::2], parts[1::2], strict=True)}


def playbook_for(category: str) -> str:
    """The section for `category`: exact heading key first, then its family (time:*/tz share
    one section; order:combined falls back to order:victim)."""
    sections = {h.split(" (")[0]: b for h, b in playbook_sections().items()}
    key = category
    if category.startswith("time:") or category == "tz":
        key = "time:<edge>"
    elif category.startswith("order:") and category not in sections:
        key = "order:victim"
    if key not in sections:
        raise ValueError(f"no playbook for category {category!r}")
    return sections[key]


def _split_nodeid(nodeid: str) -> tuple[str, list[str]]:
    path, *names = nodeid.split("::")
    return path, [n.split("[", 1)[0] for n in names]  # drop parametrize ids


def snippet(root: Path, nodeid: str) -> Snippet:
    """Source of the test function `nodeid` names, decorators included."""
    path, names = _split_nodeid(nodeid)
    text = (root / path).read_text()
    body: list[ast.stmt] = ast.parse(text).body
    node: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef | None = None
    for name in names:
        node = next(
            (
                n
                for n in body
                if isinstance(n, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef)
                and n.name == name
            ),
            None,
        )
        if node is None:
            raise FlakyAnythingError(
                f"{nodeid}: no {name} in {path}", hint="the test moved; re-run diagnose"
            )
        body = node.body if isinstance(node, ast.ClassDef) else []
    assert node is not None  # a test nodeid always names at least the function
    start = min([node.lineno, *(d.lineno for d in node.decorator_list)])
    lines = text.splitlines()[start - 1 : node.end_lineno]
    return Snippet(nodeid=nodeid, path=path, source="\n".join(lines))


def _module_paths(root: Path, module: str) -> list[Path]:
    rel = module.replace(".", "/")
    return [
        p for base in (root, root / "src") for p in (base / rel / "__init__.py", base / f"{rel}.py")
    ]


def imported_files(root: Path, test_file: Path) -> list[Path]:
    """Files inside `root` imported by `test_file` (`from pkg import mod` counts pkg and
    pkg/mod). One level deep; site-packages and the stdlib never resolve inside root."""
    # ponytail: direct imports only; follow imports transitively if agents lack context
    tree = ast.parse(test_file.read_text())
    modules: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules += [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            if node.level:  # relative: anchor at the importing file's package
                pkg = test_file.parent
                for _ in range(node.level - 1):
                    pkg = pkg.parent
                prefix = ".".join(pkg.relative_to(root).parts)
                base = ".".join(p for p in (prefix, node.module or "") if p)
            else:
                base = node.module or ""
            modules += [base] + [f"{base}.{a.name}" for a in node.names]
    found = [p for m in modules if m for p in _module_paths(root, m) if p.is_file()]
    venv = {root / ".venv", root / "venv"}
    return list(dict.fromkeys(p for p in found if not any(v in p.parents for v in venv)))


def _conftests(root: Path, test_file: Path) -> list[Path]:
    dirs = [d for d in reversed(test_file.parents) if d == root or root in d.parents]
    return [d / "conftest.py" for d in dirs if (d / "conftest.py").is_file()]


def build_context(root: Path, d: Diagnosis, repro: Repro | None) -> FixContext:
    tests = [n for n in (d.nodeid, d.polluter, d.state_setter) if n]
    test_files = list(dict.fromkeys(root / _split_nodeid(n)[0] for n in tests))
    paths: list[Path] = []
    for tf in test_files:
        paths += [*_conftests(root, tf), tf, *imported_files(root, tf)]
    sections = playbook_sections()
    return FixContext(
        nodeid=d.nodeid,
        category=d.category,
        necessary_knobs=d.necessary_knobs,
        explanation=d.explanation,
        measured_rate=d.measured_rate,
        replays=len(d.replay.trial_ids),
        repro=repro,
        victim=snippet(root, d.nodeid),
        polluter=snippet(root, d.polluter) if d.polluter else None,
        state_setter=snippet(root, d.state_setter) if d.state_setter else None,
        files={p.relative_to(root).as_posix(): p.read_text() for p in dict.fromkeys(paths)},
        playbook=playbook_for(d.category),
        rules=next(b for h, b in sections.items() if h.startswith(UNIVERSAL)),
    )
