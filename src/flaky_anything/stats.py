"""Statistics behind every number we print (hard rule 8). stdlib only: math + statistics."""

import math
from statistics import NormalDist


def wilson_interval(failures: int, n: int, confidence: float = 0.95) -> tuple[float, float]:
    """Wilson score interval for a failure rate of `failures` out of `n` trials."""
    if not 0 <= failures <= n:
        raise ValueError(f"need 0 <= failures <= n, got {failures}/{n}")
    if n == 0:
        return (0.0, 1.0)
    z = NormalDist().inv_cdf(1 - (1 - confidence) / 2)
    p = failures / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return (max(0.0, centre - half), min(1.0, centre + half))


def zero_failure_upper_bound(n: int, confidence: float = 0.95) -> float:
    """Exact one-sided upper bound on the failure rate after 0 failures in `n` runs:
    the largest p with (1 - p)**n >= 1 - confidence (n = 500 → 0.60% at 95%)."""
    if n < 1:
        raise ValueError(f"need n >= 1 runs, got {n}")
    if not 0 < confidence < 1:
        raise ValueError(f"need 0 < confidence < 1, got {confidence}")
    return 1 - float((1 - confidence) ** (1 / n))


def fisher_exact(a: int, b: int, c: int, d: int) -> float:
    """Two-sided Fisher exact p-value for the 2x2 table [[a, b], [c, d]], e.g. failures/passes
    before vs after a fix: the total probability of tables at most as likely as this one, with
    the margins fixed (scipy's convention, including its 1e-7 relative tolerance on ties)."""
    if min(a, b, c, d) < 0:
        raise ValueError(f"need non-negative counts, got {[a, b, c, d]}")
    row1, col1, n = a + b, a + c, a + b + c + d
    total = math.comb(n, col1)

    def prob(x: int) -> float:  # P(top-left cell = x) under the hypergeometric null
        return math.comb(row1, x) * math.comb(n - row1, col1 - x) / total

    observed = prob(a)
    lo, hi = max(0, col1 - (n - row1)), min(row1, col1)
    p = sum(q for x in range(lo, hi + 1) if (q := prob(x)) <= observed * (1 + 1e-7))
    return min(1.0, p)
