"""Report (ARCHITECTURE.md §report): every stored diagnosis with its fix, if any, as markdown
or JSON. Read-only: every number shown was measured earlier and stored (hard rule 4); the
bound comes from stats.py via the stored Verification (hard rule 8)."""

from pathlib import Path
from typing import Literal

from pydantic import BaseModel

from flaky_anything.diagnose import Diagnosis
from flaky_anything.errors import FlakyAnythingError
from flaky_anything.fix.guards import is_test_file
from flaky_anything.fix.loop import FIXES, FixOutcome, fix_id
from flaky_anything.repro import plain_command
from flaky_anything.runner import STATE_DIR
from flaky_anything.store import Store


class Entry(BaseModel):
    nodeid: str
    category: str
    root_cause: str
    repro: str | None  # command; None when uncontrolled or the repro needs the plugin
    replayed: str  # "10/10": failures of the diagnosed config in its replays
    fix: Literal["none", "verified", "rejected"]
    diff: str = ""
    explanation: str = ""  # the fix's, from the model
    runs: int = 0  # perturbed verify runs of the accepted fix
    confidence: float = 0.0
    bound: float | None = None
    flags: list[str] = []


def root_cause(d: Diagnosis) -> str:
    """One sentence on why `d.nodeid` fails."""
    if d.category == "order:victim" and d.polluter:
        return f"`{d.polluter}` leaves shared state behind that breaks it when it runs first."
    if d.category == "order:brittle" and d.state_setter:
        return f"It only passes after `{d.state_setter}` has set up state it relies on."
    if d.category == "order:combined":
        return f"These earlier tests together break it: {', '.join(d.combination)}."
    if d.category == "uncontrolled" or not d.explanation:
        return (
            "It fails without any input we control (order, seeds, clock, time zone), e.g. "
            "real randomness, threads, network or wall time."
        )
    return f"It depends on a hidden input: {'; '.join(d.explanation)}."


def _flags(out: FixOutcome) -> list[str]:
    last = out.attempts[-1]
    flags = list(last.flags)
    prod = [c.path for c in last.patch.files if not is_test_file(c.path)] if last.patch else []
    if prod:  # from the paths, not the model's own touches_production_code
        flags.insert(0, f"production code changed: {', '.join(prod)}")
    return flags


def entry(root: Path, d: Diagnosis) -> Entry:
    rep = d.replay
    e = Entry(
        nodeid=d.nodeid,
        category=d.category,
        root_cause=root_cause(d),
        repro=plain_command(d.minimal_config, d.necessary_knobs) if d.minimal_config else None,
        replayed=f"{len(rep.failed_trial_ids)}/{len(rep.trial_ids)}",
        fix="none",
    )
    saved = root / STATE_DIR / FIXES / f"{fix_id(d.nodeid)}.json"
    if not saved.exists():
        return e
    out = FixOutcome.model_validate_json(saved.read_text())
    patch = saved.with_suffix(".patch")  # next to it, wherever the project lives now
    if not out.ok or not patch.exists():
        e.fix = "rejected"
        return e
    v = out.attempts[-1].verification
    e.fix, e.diff, e.flags = "verified", patch.read_text(), _flags(out)
    last = out.attempts[-1].patch
    e.explanation = last.explanation if last else ""
    if v is not None:
        e.runs, e.confidence, e.bound = v.runs, v.confidence, v.bound
    return e


def build_report(root: Path) -> list[Entry]:
    with Store(root) as store:
        ds = [Diagnosis.model_validate_json(raw) for raw in store.diagnoses()]
    return [entry(root, d) for d in sorted(ds, key=lambda d: d.nodeid)]


def render_markdown(entries: list[Entry]) -> str:
    fixed = sum(e.fix == "verified" for e in entries)
    lines = ["# Flaky test report", "", f"{len(entries)} diagnosed, {fixed} fixed and verified."]
    for e in entries:
        lines += ["", f"## `{e.nodeid}`", "", f"**{e.category}**: {e.root_cause}", ""]
        lines.append(f"The diagnosed config failed {e.replayed} replays.")
        if e.repro:
            lines += ["", "Reproduce:", "", "```bash", e.repro, "```"]
        elif e.category != "uncontrolled":
            lines += ["", f"Reproduce: `flaky-anything repro {e.nodeid}` (needs the plugin)."]
        if e.fix == "verified":
            lines += ["", "Fix:", "", "```diff", e.diff.rstrip("\n"), "```"]
            if e.bound is not None:
                lines += [
                    "",
                    f"Verified: 0/{e.runs} failures in perturbed runs → failure rate "
                    f"< {e.bound:.2%} ({e.confidence:.0%} confidence).",
                ]
            lines += [*(["", "Flags:"] if e.flags else []), *(f"- {f}" for f in e.flags)]
        elif e.fix == "rejected":
            lines += ["", "Fix: attempted, no patch passed the guards and verification."]
        elif e.category == "uncontrolled":
            lines += ["", "Fix: needs a human; no reproducer to verify a fix against."]
        else:
            lines += ["", f"Fix: none yet; run `flaky-anything fix {e.nodeid}`."]
    return "\n".join(lines) + "\n"


def render_pr(e: Entry) -> tuple[str, str]:
    """PR title and body for a verified fix (body for `gh pr create --body-file -`)."""
    if e.fix != "verified":
        raise FlakyAnythingError(
            f"no verified fix for {e.nodeid}", hint=f"run `flaky-anything fix {e.nodeid}` first"
        )
    title = f"Fix flaky test {e.nodeid.split('::')[-1]} ({e.category})"
    lines = [
        "## Why it was flaky",
        "",
        f"`{e.nodeid}` was flaky. **{e.category}**: {e.root_cause}",
        "",
        f"flaky-anything replayed the failing configuration: it failed {e.replayed} times.",
    ]
    if e.repro:
        lines += ["", "Reproduce on the base branch:", "", "```bash", e.repro, "```"]
    prod = [f for f in e.flags if f.startswith("production code changed")]
    if prod:
        lines += [
            "",
            f"> [!WARNING]\n> This fix changes production code ({prod[0].split(': ', 1)[1]}).",
        ]
        lines.append("> The flaky test may have found a real bug; review that part closely.")
    lines += ["", "## The fix", "", e.explanation or "(no explanation given)"]
    if e.bound is not None:
        lines += [
            "",
            "## Verification",
            "",
            "- The reproducer now passes.",
            f"- 0/{e.runs} failures over runs with randomised test order, seeds, clock and time"
            f" zone → failure rate < {e.bound:.2%} ({e.confidence:.0%} confidence).",
            "- Static guard: no assertions removed, no skips/retries added.",
            "- Mutation guard: "
            + (
                "inconclusive, the original test catches none of the injected bugs."
                if any(f.startswith("mutation guard inconclusive") for f in e.flags)
                else "the fixed test still catches every injected bug the original caught."
            ),
        ]
    rest = [f for f in e.flags if f not in prod and not f.startswith("mutation guard")]
    if rest:
        lines += ["", "## Flags", "", *(f"- {f}" for f in rest)]
    lines += ["", "---", "Found, fixed and verified with flaky-anything."]
    return title, "\n".join(lines) + "\n"
