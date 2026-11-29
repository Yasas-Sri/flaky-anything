# Fix playbooks

These are injected into the fix agent's prompt (`fix/context.py`) for the diagnosed category.
They are also the contract that `fix/guards.py` enforces.

## Universal rules (always included in the prompt)
1. The goal is to make the test **deterministic while testing the same behaviour**. A fix that
   makes the test pass by testing less is a failed fix.
2. Never: delete or loosen assertions; add `skip`, `skipif`, `xfail`, `flaky`, retry/rerun
   decorators or loops; wrap assertions in `try/except`; increase timeouts/sleeps as the fix;
   delete the test.
3. If the root cause is a **bug in production code**, fix the production code and say so
   (`touches_production_code: true`). The flaky test was right.
4. Make the smallest change that removes the dependence on the hidden input. Match the
   project's existing style, fixtures and libraries (e.g. if it already uses `freezegun`, use it).
5. Output: changed files with full new content, plus a 2–4 sentence explanation naming the
   hidden input and how the fix removes the dependence.

## order:victim (a previous test leaves state behind)
Preferred, in order:
1. Fix the **polluter** to clean up after itself (fixture with teardown, `monkeypatch`,
   `tmp_path`, context manager) — this fixes every possible victim, not just this one.
2. Add an autouse fixture (scoped to the module/package) that resets the shared state.
3. Make the production code avoid hidden module-level mutable state if that's clearly the design bug.
Don't: just reorder tests, or reset state inside the victim only (hides the bug for other victims) unless 1–2 are impossible.

## order:brittle (test only passes if another test ran first)
Make the test establish its own preconditions (fixture/`monkeypatch.setenv`/explicit setup).
Don't rely on or add test-ordering plugins.

## time:<edge> (month end, midnight, leap day, year end) and tz
1. If production code mishandles the edge (e.g. `replace(month=m+1)` on the 31st), **fix the
   production code** and add/keep a test that pins the edge explicitly.
2. If the test reads the wall clock where the code under test accepts an injected clock/date,
   pass a fixed value.
3. Otherwise freeze time in the test with the library the project already uses
   (`time-machine` or `freezegun`); if none, prefer `time-machine`.
4. Time zone: make the test/code explicit about tz (aware datetimes, `zoneinfo`), or set TZ via
   `monkeypatch.setenv` + `time.tzset()` in a fixture when the code legitimately depends on local time.
Bonus (encouraged): parametrize the test over the edge that broke it so the regression stays covered.

## seed:random
1. If the test asserts a property that is actually not guaranteed by the code (e.g. two random
   picks differ), the **test's expectation is wrong** — assert the true property instead, or
   seed/inject the RNG used by the code under test.
2. Prefer injecting a `random.Random(seed)` instance over global `random.seed()` in tests.

## seed:hash (set/dict ordering of str/bytes keys under PYTHONHASHSEED)
1. If output order matters to users, fix the production code to produce a deterministic order
   (`sorted(...)`).
2. If order doesn't matter, compare as sets / sorted lists in the test. (This is the one case
   where changing the comparison is legitimate; the static guard allows `==` on `sorted()`/`set()`
   wrappers but flags it for review.)

## combined
Address each necessary knob using its playbook; explain how they interact (e.g. DST day only
exists in that tz).

## uncontrolled
Do not attempt an automated fix. Report: what was tried, the observed rate, the failure
signatures, and likely sources (os.urandom, threads, network, filesystem, real wall time).
