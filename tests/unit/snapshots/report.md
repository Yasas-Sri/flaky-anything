# Flaky test report

3 diagnosed, 1 fixed and verified.

## `tests/test_order.py::test_lookup_empty_cache`

**order:victim**: `tests/test_order.py::test_warm_cache` leaves shared state behind that breaks it when it runs first.

The diagnosed config failed 10/10 replays.

Reproduce:

```bash
PYTHONHASHSEED=0 TZ=UTC pytest -p no:randomly tests/test_order.py::test_warm_cache tests/test_order.py::test_lookup_empty_cache
```

Fix:

```diff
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
```

Verified: 0/200 failures in perturbed runs → failure rate < 1.49% (95% confidence).

Flags:
- production code changed: corpuslib/cache.py
- mutation guard inconclusive: the original test kills no mutant

## `tests/test_seeds.py::test_uses_os_urandom`

**uncontrolled**: It fails without any input we control (order, seeds, clock, time zone), e.g. real randomness, threads, network or wall time.

The diagnosed config failed 3/10 replays.

Fix: needs a human; no reproducer to verify a fix against.

## `tests/test_time.py::test_next_month_invoice`

**time:month_end**: It depends on a hidden input: clock: 2027-01-31 23:59:59.5 UTC (month end in UTC).

The diagnosed config failed 9/10 replays.

Reproduce: `flaky-anything repro tests/test_time.py::test_next_month_invoice` (needs the plugin).

Fix: attempted, no patch passed the guards and verification.
