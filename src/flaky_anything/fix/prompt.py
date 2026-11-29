"""FixContext -> one markdown prompt any agent can take (no API key needed)."""

from flaky_anything.fix.context import FixContext, Snippet

OUTPUT_CONTRACT = """\
Reply with only a JSON object:

```json
{
  "files": [{"path": "<path relative to the project root>", "new_content": "<full file>"}],
  "explanation": "<2-4 sentences: the hidden input and how the change removes the dependence>",
  "touches_production_code": false
}
```
List only files you change, each with its complete new content. Set
`touches_production_code` to true if any changed file is not a test file or conftest."""


NO_FIX = "Do not change any file. Reply with the report the playbook describes."


def _code(text: str, lang: str = "python") -> str:
    fence = "````" if "```" in text else "```"
    return f"{fence}{lang}\n{text.rstrip()}\n{fence}"


def _snippet(title: str, s: Snippet | None) -> list[str]:
    return [] if s is None else [f"### {title}: `{s.nodeid}`", _code(s.source), ""]


def render_prompt(ctx: FixContext) -> str:
    rate = f"{ctx.measured_rate:.0%} of {ctx.replays} replays"
    lines = [
        f"# Fix the flaky test `{ctx.nodeid}`",
        "",
        "flaky-anything diagnosed this test. Make it deterministic while testing the same"
        " behaviour.",
        "",
        "## Diagnosis",
        f"- Root cause category: `{ctx.category}`",
        f"- Necessary hidden inputs: {', '.join(ctx.necessary_knobs) or 'none (uncontrolled)'}",
        f"- Diagnosed config failed in {rate}",
        *(f"- {e}" for e in ctx.explanation),
        "",
        "## Reproducer",
    ]
    if ctx.repro is None:
        lines += ["No deterministic reproducer exists (cause outside our knobs).", ""]
    else:
        r = ctx.repro
        lines += [
            f"Run from the project root; it failed {r.failed}/{r.runs} runs just now:",
            _code(r.command, "bash"),
            "After your fix it must pass.",
            "",
        ]
    lines += [
        "## Tests involved",
        *_snippet("Victim", ctx.victim),
        *_snippet("Polluter", ctx.polluter),
        *_snippet("State setter", ctx.state_setter),
        "## Files",
    ]
    for path, text in ctx.files.items():
        lines += [f"### `{path}`", _code(text), ""]
    lines += [
        f"## Playbook for `{ctx.category}`",
        ctx.playbook,
        "",
        "## Rules (a fix that breaks one is rejected)",
        ctx.rules,
        "",
        "## Output",
        OUTPUT_CONTRACT if ctx.category != "uncontrolled" else NO_FIX,
        "",
    ]
    return "\n".join(lines)
