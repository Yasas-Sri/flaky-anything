"""report: snapshot of the markdown for fixed fixture diagnoses (M8 acceptance).
Regenerate after an intended change with UPDATE_SNAPSHOTS=1 and review the diff."""

import json
import os
from pathlib import Path

import pytest
from typer.testing import CliRunner

from flaky_anything.cli import app
from flaky_anything.config import ClockSpec
from flaky_anything.diagnose import Diagnosis, Replay
from flaky_anything.fix.backends import FileChange, Patch
from flaky_anything.fix.loop import FIXES, Attempt, FixOutcome, fix_id
from flaky_anything.fix.mutate import MutationReport
from flaky_anything.knobs.order import explicit
from flaky_anything.knobs.registry import baseline_config
from flaky_anything.report import build_report, render_markdown, render_pr
from flaky_anything.runner import STATE_DIR
from flaky_anything.stats import zero_failure_upper_bound
from flaky_anything.store import Store
from flaky_anything.verify import Verification

SNAPSHOT = Path(__file__).parent / "snapshots" / "report.md"
V, P = "tests/test_order.py::test_lookup_empty_cache", "tests/test_order.py::test_warm_cache"
T = "tests/test_time.py::test_next_month_invoice"
U = "tests/test_seeds.py::test_uses_os_urandom"
DIFF = """\
diff --git a/corpuslib/cache.py b/corpuslib/cache.py
--- a/corpuslib/cache.py
+++ b/corpuslib/cache.py
@@ -1,2 +1,3 @@
 _CACHE = {}
+# cleared by the fixture
diff --git a/tests/test_order.py b/tests/test_order.py
--- a/tests/test_order.py
+++ b/tests/test_order.py
@@ -1,1 +1,2 @@
+cache.clear()
"""


def replay(cfg_id: str, nodeid: str, failed: int) -> Replay:
    ids = [f"t{i}" for i in range(10)]
    return Replay(config_id=cfg_id, nodeid=nodeid, trial_ids=ids, failed_trial_ids=ids[:failed])


def diagnoses() -> list[Diagnosis]:
    order = explicit(baseline_config([P, V]), [P, V])
    month_end = baseline_config([T]).model_copy(
        update={"clock": ClockSpec.model_validate({"instant": "2027-01-31T23:59:59.5Z"})}
    )
    return [
        Diagnosis(
            nodeid=V,
            category="order:victim",
            config_id=order.config_id,
            measured_rate=1.0,
            signature_id=None,
            necessary_knobs=["order"],
            minimal_config=order,
            polluter=P,
            explanation=["order: as listed"],
            replay=replay(order.config_id, V, 10),
        ),
        Diagnosis(
            nodeid=T,
            category="time:month_end",
            config_id=month_end.config_id,
            measured_rate=0.9,
            signature_id=None,
            necessary_knobs=["clock"],
            minimal_config=month_end,
            explanation=["clock: 2027-01-31 23:59:59.5 UTC (month end in UTC)"],
            replay=replay(month_end.config_id, T, 9),
        ),
        Diagnosis(
            nodeid=U,
            category="uncontrolled",
            config_id="c0ffee",
            measured_rate=0.3,
            signature_id=None,
            replay=replay("c0ffee", U, 3),
        ),
    ]


def save_fix(root: Path, nodeid: str, ok: bool) -> None:
    fixes = root / STATE_DIR / FIXES
    fixes.mkdir(parents=True, exist_ok=True)
    patch = Patch(
        files=[
            FileChange(path="corpuslib/cache.py", new_content="x"),
            FileChange(path="tests/test_order.py", new_content="y"),
        ],
        explanation="Clear the cache in an autouse fixture so no test sees another's entries.",
        touches_production_code=False,  # the model under-reports; the paths decide
    )
    v = Verification(
        nodeid=nodeid,
        repro_runs=10,
        repro_failures=0,
        runs=200,
        failures=0,
        confidence=0.95,
        bound=zero_failure_upper_bound(200, 0.95),
        failing_config=None,
    )
    attempt = Attempt(
        n=1,
        patch=patch,
        rejected=[] if ok else ["verify: 1 failure(s) in 7 perturbed runs"],
        flags=["mutation guard inconclusive: the original test kills no mutant"],
        mutation=MutationReport(mutants=0, killed_original=[], killed_fixed=[]),
        verification=v if ok else None,
    )
    fid = fix_id(nodeid)
    out = FixOutcome(nodeid=nodeid, fix_id=fid, worktree=None, attempts=[attempt])
    (fixes / f"{fid}.json").write_text(out.model_dump_json())
    if ok:
        (fixes / f"{fid}.patch").write_text(DIFF)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    with Store(tmp_path) as store:
        for d in diagnoses():
            store.save_diagnosis(d.nodeid, d.model_dump_json())
    save_fix(tmp_path, V, ok=True)
    save_fix(tmp_path, T, ok=False)
    return tmp_path


def test_markdown_snapshot(root: Path) -> None:
    md = render_markdown(build_report(root))
    if os.environ.get("UPDATE_SNAPSHOTS"):
        SNAPSHOT.write_text(md)
    assert md == SNAPSHOT.read_text()


def test_json_and_cli(root: Path) -> None:
    r = CliRunner().invoke(app, ["report", str(root), "--format", "json"])
    assert r.exit_code == 0, r.output
    by_id = {e["nodeid"]: e for e in json.loads(r.output)}
    assert [by_id[n]["fix"] for n in (V, T, U)] == ["verified", "rejected", "none"]
    assert by_id[V]["bound"] == zero_failure_upper_bound(200, 0.95)
    assert by_id[V]["flags"][0] == "production code changed: corpuslib/cache.py"
    assert by_id[U]["repro"] is None
    md = CliRunner().invoke(app, ["report", str(root)])
    assert md.output == SNAPSHOT.read_text()
    assert CliRunner().invoke(app, ["report", str(root), "--format", "x"]).exit_code != 0


def test_empty_project(tmp_path: Path) -> None:
    assert build_report(tmp_path) == []
    assert render_markdown([]).startswith("# Flaky test report\n\n0 diagnosed, 0 fixed")


PR_SNAPSHOT = Path(__file__).parent / "snapshots" / "pr.md"


def test_pr_snapshot_and_cli(root: Path) -> None:
    [e] = [e for e in build_report(root) if e.nodeid == V]
    title, body = render_pr(e)
    if os.environ.get("UPDATE_SNAPSHOTS"):
        PR_SNAPSHOT.write_text(f"{title}\n\n{body}")
    assert f"{title}\n\n{body}" == PR_SNAPSHOT.read_text()
    js = CliRunner().invoke(app, ["report", str(root), "--pr", V, "--format", "json"])
    assert json.loads(js.output) == {"title": title, "body": body}


def test_pr_needs_a_verified_fix(root: Path) -> None:
    for nodeid, why in ((T, "no verified fix"), ("tests/x.py::nope", "no diagnosis")):
        r = CliRunner().invoke(app, ["report", str(root), "--pr", nodeid])
        assert r.exit_code != 0
        assert why in str(r.exception)
