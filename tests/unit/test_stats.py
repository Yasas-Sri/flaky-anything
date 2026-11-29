import pytest

from flaky_anything.stats import fisher_exact, wilson_interval, zero_failure_upper_bound

# Reference: statsmodels 0.14 proportion_confint(k, n, alpha, method="wilson"), run once offline.
WILSON = [
    # k, n, 95% interval, 99% interval
    (1, 10, (0.017876, 0.404150), (0.011852, 0.507232)),
    (0, 10, (0.0, 0.277533), (0.0, 0.398854)),
    (5, 10, (0.236593, 0.763407), (0.184226, 0.815774)),
    (10, 10, (0.722467, 1.0), (0.601146, 1.0)),
    (3, 100, (0.010255, 0.084519), (0.007612, 0.110875)),
    (2, 20, (0.027866, 0.301034), (0.019787, 0.379498)),
]


@pytest.mark.parametrize(("k", "n", "ci95", "ci99"), WILSON)
def test_wilson_matches_statsmodels(
    k: int, n: int, ci95: tuple[float, float], ci99: tuple[float, float]
) -> None:
    assert wilson_interval(k, n) == pytest.approx(ci95, abs=1e-6)
    assert wilson_interval(k, n, confidence=0.99) == pytest.approx(ci99, abs=1e-6)


def test_wilson_degenerate_and_invalid_input() -> None:
    assert wilson_interval(0, 0) == (0.0, 1.0)
    with pytest.raises(ValueError, match="failures <= n"):
        wilson_interval(3, 2)


# Reference: scipy 1.x stats.fisher_exact(table)[1] (two-sided), run once offline.
FISHER = [
    ((3, 1, 1, 3), 0.48571428571428565),  # lady tasting tea
    ((1, 9, 11, 3), 0.0027594561852200836),  # Wikipedia's example
    ((8, 2, 1, 5), 0.034965034965034975),
    ((0, 20, 5, 15), 0.04712404712404713),
    ((10, 0, 0, 10), 1.082508822446903e-05),
    ((0, 0, 5, 5), 1.0),  # an empty row carries no evidence
    ((2, 498, 0, 500), 0.4994994994994995),
    ((7, 13, 0, 20), 0.008316008316008316),  # 7/20 failing before a fix, 0/20 after
]


@pytest.mark.parametrize(("table", "p"), FISHER)
def test_fisher_exact_matches_scipy(table: tuple[int, int, int, int], p: float) -> None:
    assert fisher_exact(*table) == pytest.approx(p, rel=1e-12)


def test_fisher_exact_is_symmetric_and_validates() -> None:
    assert fisher_exact(1, 9, 11, 3) == pytest.approx(fisher_exact(11, 3, 1, 9), rel=1e-12)
    assert fisher_exact(1, 9, 11, 3) == pytest.approx(fisher_exact(1, 11, 9, 3), rel=1e-12)
    with pytest.raises(ValueError, match="non-negative"):
        fisher_exact(-1, 2, 3, 4)


@pytest.mark.parametrize(
    ("n", "confidence", "bound"),
    [
        (500, 0.95, 0.005973552),  # PLAN: "0/500 failures → failure rate < 0.60%"
        (200, 0.95, 0.014867039),
        (20, 0.95, 0.139108341),
        (1, 0.95, 0.95),
        (500, 0.99, 0.009168055),
    ],
)
def test_zero_failure_upper_bound(n: int, confidence: float, bound: float) -> None:
    got = zero_failure_upper_bound(n, confidence)
    assert got == pytest.approx(bound, abs=1e-9)  # closed form, independently evaluated
    assert (1 - got) ** n == pytest.approx(1 - confidence)  # the defining equation


def test_zero_failure_upper_bound_validates() -> None:
    with pytest.raises(ValueError, match="n >= 1"):
        zero_failure_upper_bound(0)
    with pytest.raises(ValueError, match="confidence"):
        zero_failure_upper_bound(10, 1.0)
