"""Uncertainty for A/B summaries: bootstrap intervals, paired deltas, McNemar's exact test.

Everything here is deterministic for a given seed, so re-summarizing a run gives the same
intervals. Standard library only.
"""

from __future__ import annotations

import math
import random
import statistics
from collections.abc import Sequence

BOOTSTRAP_SAMPLES = 2000


def _quantile(sorted_values: Sequence[float], q: float) -> float:
    """Linear-interpolated quantile of an already sorted list."""

    pos = q * (len(sorted_values) - 1)
    low = math.floor(pos)
    high = min(low + 1, len(sorted_values) - 1)
    return sorted_values[low] + (sorted_values[high] - sorted_values[low]) * (pos - low)


def bootstrap_mean_ci(
    values: Sequence[float],
    confidence: float,
    seed: int,
    samples: int = BOOTSTRAP_SAMPLES,
) -> tuple[float, float] | None:
    """Percentile bootstrap interval for the mean; None with fewer than two values."""

    # Sorted first: the same values in any order (runs are shuffled, stores sort) must give
    # the same interval for the same seed.
    values = sorted(values)
    n = len(values)
    if n < 2:
        return None
    if min(values) == max(values):
        return (values[0], values[0])
    rng = random.Random(seed)
    means = sorted(statistics.fmean(rng.choices(values, k=n)) for _ in range(samples))
    alpha = 1 - confidence
    return (_quantile(means, alpha / 2), _quantile(means, 1 - alpha / 2))


def bootstrap_diff_ci(
    baseline: Sequence[float],
    candidate: Sequence[float],
    confidence: float,
    seed: int,
    samples: int = BOOTSTRAP_SAMPLES,
) -> tuple[float, float] | None:
    """Interval for mean(candidate) - mean(baseline), resampling each group on its own."""

    if len(baseline) < 2 or len(candidate) < 2:
        return None
    baseline, candidate = sorted(baseline), sorted(candidate)
    rng = random.Random(seed)
    diffs = sorted(
        statistics.fmean(rng.choices(candidate, k=len(candidate)))
        - statistics.fmean(rng.choices(baseline, k=len(baseline)))
        for _ in range(samples)
    )
    alpha = 1 - confidence
    return (_quantile(diffs, alpha / 2), _quantile(diffs, 1 - alpha / 2))


def mcnemar_exact_p(baseline_only: int, candidate_only: int) -> float:
    """Two-sided exact McNemar p-value from the discordant pair counts.

    ``baseline_only``: pairs where only the baseline succeeded; ``candidate_only``: the
    reverse. Under no difference each discordant pair is a fair coin flip.
    """

    n = baseline_only + candidate_only
    if n == 0:
        return 1.0
    k = min(baseline_only, candidate_only)
    tail = sum(math.comb(n, i) for i in range(k + 1)) / 2**n
    return min(1.0, 2 * tail)


def straddles(interval: tuple[float, float] | None, threshold: float) -> bool:
    """True when the threshold lies strictly inside the interval."""

    return interval is not None and interval[0] < threshold < interval[1]
