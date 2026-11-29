"""Command-line entry point. Thin: parse args, call core, render."""

import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.progress import Progress
from rich.table import Table

from flaky_anything import __version__
from flaky_anything import diagnose as diagnose_mod
from flaky_anything import hunt as hunt_mod
from flaky_anything import repro as repro_mod
from flaky_anything import verify as verify_mod
from flaky_anything.errors import FlakyAnythingError
from flaky_anything.fix import context as fix_context
from flaky_anything.fix.prompt import render_prompt
from flaky_anything.knobs.registry import DEFAULT as DEFAULT_KNOBS
from flaky_anything.selection import default_python, find_root

app = typer.Typer(help="Find flaky tests, explain why they fail, and prove the fix.")


@app.callback()
def main() -> None:
    """flaky-anything."""


@app.command("version")
def version_cmd() -> None:
    """Print the installed version."""
    typer.echo(__version__)


def _stub(name: str) -> None:
    def cmd() -> None:
        typer.echo(f"{name}: not implemented", err=True)
        raise typer.Exit(2)

    # ponytail: generated stubs; each gets a real function with its own args when implemented
    app.command(name, help=f"{name.capitalize()} (not implemented yet).")(cmd)


def _more(items: Sequence[object]) -> str:
    return f" +{len(items) - 1}" if len(items) > 1 else ""


def _pct(x: float) -> str:
    return f"{100 * x:.0f}%" if x >= 0.1 else f"{100 * x:.1f}%"


def render_hunt(report: hunt_mod.HuntReport, console: Console) -> None:
    findings = [*report.flaky, *report.broken]
    if not findings:
        console.print(f"No flaky tests found in {report.trials} trials.")
    else:
        table = Table(title="Flaky tests", title_justify="left")
        columns = ("test", "verdict", "failed", "fail rate (95% CI)", "signature", "failing config")
        for col in columns:
            table.add_column(col)
        for f in findings:
            top = f.signatures[0] if f.signatures else None
            table.add_row(
                f.nodeid,
                f.verdict,
                f"{f.failed}/{f.passed + f.failed}",
                f"{_pct(f.failure_rate)} ({_pct(f.rate_low)}-{_pct(f.rate_high)})",
                f"{top.exc_type} {top.id[:8]}{_more(f.signatures)}" if top else "-",
                f.failing_config_ids[0] + _more(f.failing_config_ids),
            )
        console.print(table)
        console.print("Rates are over the sampled configs the hunt ran, not a CI failure rate.")
    console.print(
        f"{report.trials} trials, {report.tests_selected} tests, seed {report.seed}, "
        f"knobs {','.join(report.knobs)}."
    )
    if report.budget_spent:
        console.print("[yellow]Budget spent:[/] tests not listed may still be flaky.")
    if report.flaky:
        console.print(f"Next: flaky-anything diagnose {report.flaky[0].nodeid}")


@app.command("hunt")
def hunt_cmd(
    paths: Annotated[list[str] | None, typer.Argument(help="Dirs, files or node ids.")] = None,
    from_junit: Annotated[
        list[Path] | None, typer.Option("--from-junit", help="CI JUnit XML reports.")
    ] = None,
    knobs: Annotated[str, typer.Option(help="Knobs to perturb.")] = DEFAULT_KNOBS,
    budget: Annotated[str, typer.Option(help="Wall-clock budget, e.g. 90s, 10m.")] = "10m",
    max_trials: Annotated[int | None, typer.Option(help="Stop after N trials.")] = None,
    seed: Annotated[int, typer.Option(help="Seed; same seed, same hunt.")] = 0,
    jobs: Annotated[int, typer.Option(help="Trials to run in parallel.")] = 1,
    python: Annotated[
        str | None, typer.Option(help="Interpreter of the project (default: its .venv).")
    ] = None,
    json_out: Annotated[bool, typer.Option("--json", help="Print the report as JSON.")] = False,
) -> None:
    """Find flaky tests by running them under perturbed order, seeds, clock and time zone."""
    root, rel = find_root(paths or [])
    with Console(stderr=True).status(f"hunting in {root} ..."):
        report = hunt_mod.hunt(
            root,
            rel,
            junit=from_junit or [],
            knobs=knobs,
            seed=seed,
            budget=hunt_mod.Budget(max_trials, hunt_mod.parse_duration(budget)),
            jobs=jobs,
            python=python or default_python(root),
        )
    if json_out:
        typer.echo(report.model_dump_json(indent=2))
    else:
        render_hunt(report, Console())


def _node(nodeid: str) -> tuple[Path, str]:
    root, rel = find_root([nodeid])
    if not rel or "::" not in rel[0]:
        raise FlakyAnythingError(
            f"{nodeid} is not a test node id", hint="e.g. tests/test_x.py::test_y"
        )
    return root, rel[0]


def render_diagnosis(d: diagnose_mod.Diagnosis, console: Console) -> None:
    rep = d.replay
    console.print(f"[bold]{d.nodeid}[/]  →  [bold cyan]{d.category}[/]", highlight=False)
    console.print(
        f"Replayed config {d.config_id}: failed {len(rep.failed_trial_ids)}/{len(rep.trial_ids)}."
    )
    if d.minimal_config is None:
        console.print(
            "[yellow]Not deterministic under our knobs:[/] the cause is outside order, seeds, "
            "clock and time zone (e.g. os.urandom, threads, network). No reproducer."
        )
        return
    for line in d.explanation:
        console.print(f"  needs {line}", highlight=False)
    if d.polluter:
        console.print(f"  polluter: {d.polluter} (runs first, breaks it)", highlight=False)
    if d.state_setter:
        console.print(f"  fails alone; passes after: {d.state_setter}", highlight=False)
    if d.combination:
        console.print(f"  needs these tests together: {', '.join(d.combination)}", highlight=False)
    if d.minimal and d.minimal.capped:
        console.print("[yellow]  search capped: that set is small, not proven minimal[/]")
    console.print(f"Next: flaky-anything repro {d.nodeid}", highlight=False)


@app.command("diagnose")
def diagnose_cmd(
    nodeid: Annotated[str, typer.Argument(help="Node id of a test the hunt found failing.")],
    config_id: Annotated[
        str | None, typer.Option(help="Failing config to diagnose (default: its first).")
    ] = None,
    replays: Annotated[int, typer.Option(help="Replays per step.")] = diagnose_mod.REPLAYS,
    jobs: Annotated[int, typer.Option(help="Trials to run in parallel.")] = 1,
    python: Annotated[
        str | None, typer.Option(help="Interpreter of the project (default: its .venv).")
    ] = None,
    json_out: Annotated[bool, typer.Option("--json", help="Print the diagnosis as JSON.")] = False,
) -> None:
    """Explain why a test fails: replay its failing config, ablate knobs, find the polluter."""
    root, node = _node(nodeid)
    with Console(stderr=True).status(f"diagnosing {node} ..."):
        d = diagnose_mod.diagnose(
            root,
            node,
            config_id=config_id,
            replays=replays,
            jobs=jobs,
            python=python or default_python(root),
        )
    if json_out:
        typer.echo(d.model_dump_json(indent=2))
    else:
        render_diagnosis(d, Console())


@app.command("repro")
def repro_cmd(
    nodeid: Annotated[str, typer.Argument(help="Node id of a diagnosed test.")],
    check: Annotated[int, typer.Option(help="Run the command N times.")] = repro_mod.CHECKS,
    jobs: Annotated[int, typer.Option(help="Checks to run in parallel.")] = 1,
    python: Annotated[
        str | None, typer.Option(help="Interpreter of the project (default: its .venv).")
    ] = None,
    json_out: Annotated[bool, typer.Option("--json", help="Print the result as JSON.")] = False,
) -> None:
    """Print a copy-pasteable command that reproduces the failure, and how often it did."""
    root, node = _node(nodeid)
    d = diagnose_mod.load_diagnosis(root, node)
    if d.minimal_config is None:
        raise FlakyAnythingError(
            f"{node} is {d.category}: no deterministic reproducer exists",
            hint="the cause is outside our knobs; see `flaky-anything diagnose`",
        )
    with Console(stderr=True).status(f"checking the reproducer {check}x ..."):
        r = repro_mod.repro(
            d.minimal_config,
            d.necessary_knobs,
            root,
            runs=check,
            jobs=jobs,
            python=python or default_python(root),
        )
    if json_out:
        typer.echo(r.model_dump_json(indent=2))
    else:
        console = Console()
        console.print(f"# from {root}", highlight=False)
        console.print(r.command, highlight=False, soft_wrap=True)
        style = "green" if r.failed == r.runs else "yellow"
        console.print(f"[{style}]fails {r.failed}/{r.runs}[/] (run verbatim just now)")
    if r.failed != r.runs:
        raise typer.Exit(1)


@app.command("verify")
def verify_cmd(
    nodeid: Annotated[str, typer.Argument(help="Node id of a diagnosed test.")],
    runs: Annotated[int, typer.Option(help="Perturbed trials to run.")] = verify_mod.RUNS,
    confidence: Annotated[float, typer.Option(help="Confidence of the bound.")] = 0.95,
    seed: Annotated[int, typer.Option(help="Seed for the perturbed configs.")] = 0,
    jobs: Annotated[int, typer.Option(help="Trials to run in parallel.")] = 1,
    python: Annotated[
        str | None, typer.Option(help="Interpreter of the project (default: its .venv).")
    ] = None,
    json_out: Annotated[bool, typer.Option("--json", help="Print the result as JSON.")] = False,
) -> None:
    """Prove a fix: the reproducer passes, then N perturbed runs pass. Exits 1 on any failure."""
    root, node = _node(nodeid)
    with Progress(console=Console(stderr=True), transient=True) as bar:
        task = bar.add_task("perturbed runs", total=runs)
        v = verify_mod.verify(
            root,
            node,
            runs=runs,
            confidence=confidence,
            seed=seed,
            jobs=jobs,
            python=python or default_python(root),
            progress=lambda done: bar.update(task, completed=done),
        )
    if json_out:
        typer.echo(v.model_dump_json(indent=2))
    else:
        console = Console()
        if v.repro_failures:
            console.print(f"[red]reproducer still fails {v.repro_failures}/{v.repro_runs}[/]")
        elif v.failures:
            console.print(f"[red]failed in perturbed run {v.runs}[/]")
        else:
            if v.repro_runs:
                console.print(f"reproducer passes {v.repro_runs}/{v.repro_runs}")
            assert v.bound is not None
            console.print(
                f"[green]0/{v.runs} failures → failure rate < {v.bound:.2%} "
                f"({v.confidence:.0%} confidence)[/]"
            )
        if v.failing_config is not None:
            console.print("failing config:", v.failing_config.canonical_json(), highlight=False)
    if not v.passed:
        raise typer.Exit(1)


@app.command("fix")
def fix_cmd(
    nodeid: Annotated[str, typer.Argument(help="Node id of a diagnosed test.")],
    emit_prompt: Annotated[
        bool, typer.Option("--emit-prompt", help="Print the fix prompt for any agent.")
    ] = False,
    check: Annotated[int, typer.Option(help="Run the reproducer N times.")] = repro_mod.CHECKS,
    jobs: Annotated[int, typer.Option(help="Checks to run in parallel.")] = 1,
    python: Annotated[
        str | None, typer.Option(help="Interpreter of the project (default: its .venv).")
    ] = None,
    json_out: Annotated[bool, typer.Option("--json", help="Print the context as JSON.")] = False,
) -> None:
    """Fix a diagnosed test. For now: --emit-prompt prints the prompt for your own agent."""
    if not emit_prompt:
        typer.echo("fix: only --emit-prompt is implemented yet", err=True)
        raise typer.Exit(2)
    root, node = _node(nodeid)
    d = diagnose_mod.load_diagnosis(root, node)
    r = None
    if d.minimal_config is not None:
        with Console(stderr=True).status(f"checking the reproducer {check}x ..."):
            r = repro_mod.repro(
                d.minimal_config,
                d.necessary_knobs,
                root,
                runs=check,
                jobs=jobs,
                python=python or default_python(root),
            )
    ctx = fix_context.build_context(root, d, r)
    typer.echo(ctx.model_dump_json(indent=2) if json_out else render_prompt(ctx))


for _name in ("report",):
    _stub(_name)


def run() -> None:
    """Console-script entry point: run the app, render expected errors without a traceback."""
    try:
        app()
    except FlakyAnythingError as e:
        err = Console(stderr=True)
        err.print(f"[bold red]error:[/] {e.message}", highlight=False)
        if e.hint:
            err.print(f"[yellow]hint:[/] {e.hint}", highlight=False)
        sys.exit(1)
