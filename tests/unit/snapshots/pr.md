Fix flaky test test_lookup_empty_cache (order:victim)

## Why it was flaky

`tests/test_order.py::test_lookup_empty_cache` was flaky. **order:victim**: `tests/test_order.py::test_warm_cache` leaves shared state behind that breaks it when it runs first.

flaky-anything replayed the failing configuration: it failed 10/10 times.

Reproduce on the base branch:

```bash
PYTHONHASHSEED=0 TZ=UTC pytest -p no:randomly tests/test_order.py::test_warm_cache tests/test_order.py::test_lookup_empty_cache
```

> [!WARNING]
> This fix changes production code (corpuslib/cache.py).
> The flaky test may have found a real bug; review that part closely.

## The fix

Clear the cache in an autouse fixture so no test sees another's entries.

## Verification

- The reproducer now passes.
- 0/200 failures over runs with randomised test order, seeds, clock and time zone → failure rate < 1.49% (95% confidence).
- Static guard: no assertions removed, no skips/retries added.
- Mutation guard: inconclusive, the original test catches none of the injected bugs.

---
Found, fixed and verified with flaky-anything.
