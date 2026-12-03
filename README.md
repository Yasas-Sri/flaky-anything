# flaky-anything

**Your flaky test isn't random. Here's why it fails.**

flaky-anything turns a test that fails "sometimes" into a command that fails **every time**,
tells you the hidden input that causes it, and hands you a fix that's verified not to weaken the test.

![hunt → diagnose → repro (fails 20/20) → fix → verify (0/500, rate < 0.60% at 95%): a real session on the bundled corpus, waits shortened to 1s](https://raw.githubusercontent.com/Yasas-Sri/flaky-anything/main/assets/demo.gif)

```console
$ flaky-anything diagnose tests/test_order.py::test_lookup_empty_cache
tests/test_order.py::test_lookup_empty_cache  →  order:victim
Replayed config 5f9f450e38e620b8 (a subset of e25589614a1db3d9: the victim alone or with its file):
failed 10/10.
  needs order: as listed
  polluter: tests/test_order.py::test_warm_cache (runs first, breaks it)

$ flaky-anything repro tests/test_order.py::test_lookup_empty_cache
PYTHONHASHSEED=0 TZ=UTC pytest -p no:randomly tests/test_order.py::test_warm_cache tests/test_order.py::test_lookup_empty_cache
fails 20/20 (run verbatim just now)
```

## Install

Python 3.10+, any pytest project.

```bash
uv tool install flaky-anything            # or: pipx install flaky-anything
uv tool install 'flaky-anything[agent]'   # + the Anthropic SDK for `fix` with Claude
```

It runs your tests with your project's interpreter (`.venv` by default, or `--python`).

## Quick start

```bash
cd your-project
flaky-anything hunt --budget 10m          # find flaky tests
flaky-anything diagnose <nodeid>          # why it fails: category, minimal cause, polluter
flaky-anything repro <nodeid>             # a plain pytest command that fails, re-run 20× to prove it
flaky-anything fix <nodeid>               # model patch → guards → verify, in a git worktree
flaky-anything verify <nodeid>            # 500 perturbed runs + a confidence bound
flaky-anything report                     # every diagnosis and fix, as markdown
```

Every command takes `--json`, for scripts and agents. `--jobs N` runs trials in parallel.

`hunt` prints each flaky test with its failure rate over the configurations it tried, a
failure signature, and the configuration that failed:

```text
 test                                         verdict  failed  fail rate (95% CI)
 tests/test_order.py::test_lookup_empty_cache flaky    4/32    12% (5.0%-28%)
 tests/test_time.py::test_next_month_invoice  flaky    4/35    11% (4.5%-26%)
 ...
87 trials, 20 tests, seed 0, knobs order,hash_seed,random_seed,tz,clock.
```

Feed it your CI history to start with the tests that already flake: `hunt --from-junit report.xml`
(repeat the option for more reports).

### Fixing

`fix` asks a model for a patch, then accepts it only if it passes, in order:

1. a **static guard**: no deleted tests or assertions, no new skips, retries, sleeps or
   swallowed assertion errors, no changes to test configuration;
2. a **mutation guard**: the fixed test must still catch every injected bug the original caught;
3. the **reproducer**, which must now pass;
4. **200 perturbed runs** with no failure.

A rejection goes back to the model with the reason; at most 3 attempts. Everything happens in a
git worktree under `.flaky-anything/worktrees/`. Your working tree is only touched by `--apply`,
and only after verification passed.

Pick any model with `FLAKY_ANYTHING_MODEL=<provider>/<model>`:

```bash
export FLAKY_ANYTHING_MODEL=anthropic/claude-opus-5-5   # ANTHROPIC_API_KEY
export FLAKY_ANYTHING_MODEL=openai/gpt-5                # OPENAI_API_KEY
export FLAKY_ANYTHING_MODEL=gemini/gemini-3-flash-preview  # GEMINI_API_KEY
export FLAKY_ANYTHING_MODEL=ollama/llama3.1             # local, no key
```

`openrouter` and `groq` work the same way; `custom` plus `FLAKY_ANYTHING_BASE_URL` takes any
OpenAI-compatible server. No key at all? `fix --emit-prompt` prints the full prompt (diagnosis,
reproducer, the rules a fix must follow) for whatever agent you already use.

`flaky-anything report --pr <nodeid>` prints a PR body (root cause, reproducer, verification) and,
on stderr, the matching `gh pr create --title … --body-file -` command to pipe it into.

## How it works

A flaky test depends on a **hidden input** it doesn't control. Each one becomes a **knob**:

| Knob | Varied over | Baseline |
|---|---|---|
| `order` | shuffled test order | collection order |
| `hash_seed` | `PYTHONHASHSEED` (set iteration order) | `0` |
| `random_seed` | `random` (and `numpy.random`) seeded per test | `0` |
| `clock` | month ends, midnight, DST days, leap days (frozen per test) | 2027-06-16 10:00 UTC |
| `tz` | `TZ`: UTC, New York, London, Kolkata, Lord Howe, Kiritimati, … | `UTC` |

Every trial runs in a **fresh pytest subprocess**, and its full knob configuration is stored.
When a trial fails:

1. **Replay** that exact configuration 10 times. If it fails every time, it's deterministic.
2. **Ablate**: put the knobs back to baseline one at a time. The ones it can't pass without are
   the cause. If it even fails at baseline (a test that only breaks in UTC), take the knobs
   from a configuration it passed under, one at a time.
3. **Minimise** the test order: bisect to the single polluter, the state-setter it relies on, or
   the smallest combination of earlier tests.
4. **Reproduce**: print the smallest command, plain `pytest` whenever the knobs allow it, and
   re-run it to say how often it fails. It only says "fails 20/20" if it just did.

Diagnosis tries the victim alone, then its own file, before replaying the whole suite.

**Verification is a bound, not a promise.** 0 failures in 500 runs means the failure rate is
below 0.60% at 95% confidence (0 in 200: below 1.49%). Not zero. The report says exactly that.

## Results

Run on popular projects with 15-minute hunts:

| Project | Flaky tests found | Root cause |
|---|---|---|
| [arrow](https://github.com/arrow-py/arrow) | 2 | `order:victim`: a custom-locale test leaves its locales registered globally |
| [dateutil](https://github.com/dateutil/dateutil) | 1 | `tz`: fails when the machine's zone is UTC (CI pins New York) |
| [click](https://github.com/pallets/click) | 59, one cause | `order:brittle`: needs a submodule another test file imports; `pytest` on that file alone fails |
| [humanize](https://github.com/python-humanize/humanize) | 0 | |
| [marshmallow](https://github.com/marshmallow-code/marshmallow) | 0 | |

Each found test has a reproducer that failed 20/20. Running the tool on these projects also
found 6 bugs in flaky-anything itself, all fixed with regression tests.

## What it can't do (yet)

- **pytest only.**
- **Races, network, `os.urandom`, real wall time** are outside the knobs. Those tests are reported
  as `uncontrolled`, with no reproducer and no fix, rather than given a made-up cause.
- **The clock is frozen while each test runs**, not during collection or import. Time read at
  import time isn't controlled.
- **A test whose node id changes on every run** (e.g. a parameter built from `datetime.now()`)
  can't be targeted. `hunt` lists it under "never ran" instead of calling the project clean.
- **Order causes are single tests** or a small set (the set search is capped, and it says so).
- **Ablation flips one knob at a time** when a test fails at the baseline value.

## License

MIT
