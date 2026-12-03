"""Minimal config -> copy-pasteable reproducer command, checked by running it verbatim."""

import os
import shlex
import subprocess
import sys
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from flaky_anything.config import TrialConfig
from flaky_anything.errors import FlakyAnythingError
from flaky_anything.knobs.base import Knob
from flaky_anything.knobs.registry import KNOBS
from flaky_anything.runner import SCRUBBED_ENV, STATE_DIR
from flaky_anything.trial_plugin import TRIAL_ENV

CHECKS = 20


class Repro(BaseModel):
    command: str  # run from the project root
    plain: bool  # no flaky-anything needed to run it
    config: TrialConfig
    runs: int
    failed: int  # runs in which the victim failed (measured, hard rule 4)


def _split(parts: list[str]) -> tuple[list[str], list[str]]:
    env = [p for p in parts if not p.startswith("-")]  # NAME=value
    return env, [a for p in parts if p.startswith("-") for a in shlex.split(p)]


def plain_command(
    config: TrialConfig, necessary: Sequence[str], knobs: Sequence[Knob[Any]] = KNOBS
) -> str | None:
    """Plain `pytest` command for `config`, or None if a necessary knob needs the plugin.
    Unnecessary knobs without a plain form are left out; the check decides if that holds."""
    parts: list[str] = []
    for knob in knobs:
        value = getattr(config, knob.name)
        part = None if value is None else knob.plain_pytest_repro(value)  # None: inherited
        if part is None:
            if knob.name in necessary:
                return None
            continue
        parts.append(part)
    env, args = _split(parts)
    return shlex.join([*env, "pytest", *args, *config.nodeids])


def plugin_command(config: TrialConfig, project_root: Path) -> str:
    """Command running `config` under the trial plugin; saves it to .flaky-anything/repros/."""
    rel = Path(STATE_DIR) / "repros" / f"{config.config_id}.json"
    (project_root / rel).parent.mkdir(parents=True, exist_ok=True)
    (project_root / rel).write_text(config.canonical_json())
    env = [f"PYTHONHASHSEED={config.hash_seed}"] if config.hash_seed is not None else []
    env += [f"TZ={config.tz}"] if config.tz is not None else []
    env.append(f"{TRIAL_ENV}={rel.as_posix()}")
    args = ["-p", "flaky_anything.trial_plugin", "-p", "no:randomly"]
    return shlex.join([*env, "pytest", *args, *config.nodeids])


def victim_failed(output: str, victim: str) -> bool:
    """Did pytest report `victim` as failed or errored? Its short summary lines read
    `FAILED <nodeid>` / `ERROR <nodeid>`, optionally followed by ` - <message>`."""
    return any(
        line.startswith((f"FAILED {victim}", f"ERROR {victim}"))
        and line.split(victim, 1)[1][:3] in ("", " - ")
        for line in output.splitlines()
    )


def check(
    command: str,
    project_root: Path,
    victim: str,
    runs: int = CHECKS,
    timeout_s: float = 120,
    jobs: int = 1,
    python: str = sys.executable,
) -> int:
    """Run `command` verbatim in a shell `runs` times; in how many `victim` failed. `pytest`
    resolves to `python`'s environment; env that would alter the run unrecorded is scrubbed (D38).

    Judged by the victim's own outcome, not the exit code: a project's `--cov-fail-under` (or
    any plugin) can exit 1 with every test passing. `-rfE` (reporting only) is appended so the
    short summary names failures even if addopts change `-r`."""
    if runs < 1:
        raise FlakyAnythingError(f"--check must be >= 1, got {runs}")
    env = {k: v for k, v in os.environ.items() if k not in SCRUBBED_ENV}
    env["PATH"] = os.pathsep.join([str(Path(python).parent), env.get("PATH", "")])

    def once(_: int) -> bool:
        proc = subprocess.run(
            ["bash", "-c", f"{command} -rfE"],
            cwd=project_root,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout_s,
        )
        return victim_failed(proc.stdout + proc.stderr, victim)

    with ThreadPoolExecutor(max_workers=jobs) as pool:
        return sum(pool.map(once, range(runs)))


def repro(
    config: TrialConfig,
    necessary: Sequence[str],
    project_root: Path,
    victim: str,
    runs: int = CHECKS,
    jobs: int = 1,
    python: str = sys.executable,
) -> Repro:
    """Plain pytest if it fails every run, else the plugin command; either way the measured
    rate of the command we print."""
    plain = plain_command(config, necessary)
    if plain is not None:
        failed = check(plain, project_root, victim, runs, config.timeout_s, jobs, python)
        if failed == runs:
            return Repro(command=plain, plain=True, config=config, runs=runs, failed=failed)
    command = plugin_command(config, project_root)
    failed = check(command, project_root, victim, runs, config.timeout_s, jobs, python)
    return Repro(command=command, plain=False, config=config, runs=runs, failed=failed)
