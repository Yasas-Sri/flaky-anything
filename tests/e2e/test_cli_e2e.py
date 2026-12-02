import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

pytestmark = pytest.mark.e2e

# The installed console script, next to the interpreter running this test.
SCRIPT = Path(sys.executable).parent / "flaky-anything"


def test_installed_console_script_lists_commands() -> None:
    out = subprocess.run(
        [str(SCRIPT), "--help"], capture_output=True, text=True, check=True, timeout=60
    ).stdout
    for cmd in ["hunt", "diagnose", "repro", "fix", "verify", "report", "version"]:
        assert cmd in out


def test_installed_console_script_reports_an_empty_project(tmp_path: Path) -> None:
    proc = subprocess.run(
        [str(SCRIPT), "report", str(tmp_path)], capture_output=True, text=True, timeout=60
    )
    assert proc.returncode == 0, proc.stderr
    assert "0 diagnosed" in proc.stdout


def test_hunt_on_the_corpus_finds_every_controlled_case_and_no_stable_test(
    tmp_path: Path,
) -> None:
    """M4 acceptance via the installed CLI (with --jobs 4 for speed; /check runs it literally)."""
    corpus = Path(__file__).parents[1] / "corpus"
    root = tmp_path / "project"
    shutil.copytree(corpus / "project", root)
    cmd = [str(SCRIPT), "hunt", str(root), "--seed", "0", "--budget", "5m", "--jobs", "4", "--json"]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    assert proc.returncode == 0, proc.stderr
    report = json.loads(proc.stdout)
    gt = tomllib.loads((corpus / "ground_truth.toml").read_text())
    flaky = {f["nodeid"] for f in report["flaky"]}
    found = flaky | {f["nodeid"] for f in report["broken"]}
    controlled = {c["nodeid"] for c in gt["cases"].values() if c["category"] != "uncontrolled"}
    assert controlled <= flaky  # U1 (os.urandom) left out: not ours to decide
    assert not found & set(gt["stable"]["nodeids"])


def test_diagnose_and_repro_match_ground_truth_for_every_controlled_case(tmp_path: Path) -> None:
    """M5 acceptance via the installed CLI (--jobs 4 for speed; /check runs it literally)."""
    corpus = Path(__file__).parents[1] / "corpus"
    root = tmp_path / "project"
    shutil.copytree(corpus / "project", root)

    def cli(*args: str) -> subprocess.CompletedProcess[str]:
        cmd = [str(SCRIPT), *args, "--jobs", "4", "--json"]
        return subprocess.run(cmd, cwd=root, capture_output=True, text=True, timeout=900)

    assert cli("hunt", "--seed", "0", "--budget", "5m").returncode == 0
    gt = tomllib.loads((corpus / "ground_truth.toml").read_text())
    for name, case in gt["cases"].items():
        if case["category"] == "uncontrolled":
            continue  # its hunt failures are luck; diagnosing them is covered in integration
        d = json.loads(cli("diagnose", case["nodeid"]).stdout)
        got = (d["category"], set(d["necessary_knobs"]), d["polluter"], d["state_setter"])
        want = (case["category"], set(case["necessary_knobs"]))
        assert got == (*want, case.get("polluter"), case.get("state_setter")), name
        proc = cli("repro", case["nodeid"], "--check", "20")
        assert proc.returncode == 0, (name, proc.stdout, proc.stderr)
        assert json.loads(proc.stdout)["failed"] == 20, name
