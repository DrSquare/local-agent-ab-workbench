"""Uncertainty in run summaries: bootstrap intervals, paired deltas, McNemar, gate outcomes."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from agent_ab.config import load_experiment
from agent_ab.runner.metrics import summarize
from agent_ab.runner.stats import (
    bootstrap_diff_ci,
    bootstrap_mean_ci,
    mcnemar_exact_p,
    straddles,
)
from agent_ab.schemas.metrics import MetricSelection
from agent_ab.telemetry.records import TaskRunResult

MOCK_EXPERIMENT = Path(__file__).resolve().parents[1] / "experiments" / "demo_mock_ab.yaml"


def _result(variant: str, task: str, ok: bool, rep: int = 1, **kw) -> TaskRunResult:
    return TaskRunResult(
        run_id="r",
        trace_id="0" * 32,
        variant=variant,
        task_id=task,
        repetition=rep,
        task_success=ok,
        latency_ms=kw.pop("latency_ms", 100),
        **kw,
    )


def _experiment(**metrics):
    experiment = load_experiment(MOCK_EXPERIMENT)
    update = {"required_gates": {"task_success": 0.8}, **metrics}
    return experiment.model_copy(update={"metrics": experiment.metrics.model_copy(update=update)})


def test_mcnemar_exact_p_values() -> None:
    assert mcnemar_exact_p(0, 0) == 1.0
    assert mcnemar_exact_p(0, 5) == pytest.approx(2 / 32)  # 5 of 5 discordant favour one side
    assert mcnemar_exact_p(5, 0) == mcnemar_exact_p(0, 5)
    assert mcnemar_exact_p(3, 3) == 1.0
    assert mcnemar_exact_p(1, 9) == pytest.approx(2 * 11 / 1024)


def test_bootstrap_intervals_are_deterministic_and_sensible() -> None:
    values = [0.0, 1.0] * 10
    first = bootstrap_mean_ci(values, 0.95, seed=7)
    assert first == bootstrap_mean_ci(values, 0.95, seed=7)
    assert first is not None and first[0] < 0.5 < first[1]
    assert bootstrap_mean_ci([1.0], 0.95, seed=7) is None  # one value: no interval
    assert bootstrap_mean_ci([0.5] * 4, 0.95, seed=7) == (0.5, 0.5)
    narrow = bootstrap_mean_ci(values * 20, 0.95, seed=7)
    assert narrow[1] - narrow[0] < first[1] - first[0]  # more data, tighter interval
    diff = bootstrap_diff_ci([0.0] * 10, [1.0] * 10, 0.95, seed=1)
    assert diff == (1.0, 1.0)
    assert straddles((0.2, 0.9), 0.8) and not straddles((0.85, 0.9), 0.8)
    assert not straddles(None, 0.8)


def test_single_runs_keep_the_old_pass_fail_behaviour() -> None:
    summary = summarize("r", _experiment(), [_result("A", "t1", True), _result("B", "t1", False)])
    a, b = summary.variants["A"], summary.variants["B"]
    assert a.metrics["task_success"].ci_low is None  # n=1: no interval
    assert (a.gates[0].status, a.gates_passed, a.gates_status) == ("pass", True, "pass")
    assert (b.gates[0].status, b.gates_passed, b.gates_status) == ("fail", False, "fail")


def test_gate_is_inconclusive_when_the_interval_includes_the_threshold() -> None:
    # 9 of 10 succeed: the mean (0.9) clears 0.8, but the 95% interval reaches below it.
    results = [_result("A", f"t{i}", i != 0) for i in range(10)]
    results += [_result("B", f"t{i}", True) for i in range(10)]
    summary = summarize("r", _experiment(), results)
    gate = summary.variants["A"].gates[0]
    assert gate.value == pytest.approx(0.9)
    assert gate.status == "inconclusive" and gate.passed is False
    assert "includes the threshold" in gate.reason
    assert summary.variants["A"].gates_status == "inconclusive"
    assert summary.variants["B"].gates[0].status == "pass"  # all 10: interval is [1, 1]


def test_gate_min_n_makes_small_samples_inconclusive() -> None:
    results = [_result("A", "t1", True), _result("B", "t1", True)]
    summary = summarize("r", _experiment(gate_min_n=5), results)
    gate = summary.variants["A"].gates[0]
    assert gate.status == "inconclusive"
    assert gate.reason == "n=1 is below gate_min_n=5"


def test_paired_comparison_uses_matched_task_runs_and_mcnemar() -> None:
    results = []
    for i in range(8):
        results.append(_result("A", f"t{i}", i < 2))  # baseline: 2 of 8
        results.append(_result("B", f"t{i}", True))  # candidate: 8 of 8
    summary = summarize("r", _experiment(), results)
    comparison = summary.comparisons["task_success"]
    assert comparison.method == "paired" and comparison.n_pairs == 8
    assert comparison.delta == pytest.approx(0.75) == summary.primary_delta
    assert comparison.ci_low > 0  # the interval excludes zero
    assert comparison.p_value == pytest.approx(2 / 64)  # 6 discordant, all favour B
    assert summary.comparisons["latency_ms"].p_value is None  # McNemar is for success only
    assert summary.comparisons["stochastic_success_rate"].ci_low is None  # aggregate metric


def test_unmatched_task_runs_fall_back_to_an_unpaired_interval() -> None:
    results = [_result("A", f"a{i}", i % 2 == 0) for i in range(6)]
    results += [_result("B", f"b{i}", True) for i in range(6)]
    comparison = summarize("r", _experiment(), results).comparisons["task_success"]
    assert comparison.method == "unpaired" and comparison.n_pairs == 0
    assert comparison.p_value is None
    assert comparison.ci_low is not None and comparison.ci_low <= comparison.delta


def test_summary_settings_are_validated() -> None:
    base = {"primary": "task_success"}
    assert MetricSelection.model_validate(base).confidence == 0.95
    for bad in ({"confidence": 1.0}, {"confidence": 0.4}, {"gate_min_n": 0}):
        with pytest.raises(ValidationError):
            MetricSelection.model_validate({**base, **bad})


def test_intervals_do_not_depend_on_result_order() -> None:
    values = [1.0] * 17 + [0.0] * 3
    shuffled = values[::-1][5:] + values[::-1][:5]
    assert bootstrap_mean_ci(values, 0.95, 42) == bootstrap_mean_ci(shuffled, 0.95, 42)
    assert bootstrap_diff_ci(values, shuffled[:12], 0.95, 3) == bootstrap_diff_ci(
        shuffled, values[:12][::-1], 0.95, 3
    )
    results = [_result("A", f"t{i}", i % 7 != 0) for i in range(20)]
    results += [_result("B", f"t{i}", i % 5 != 0) for i in range(20)]
    forward = summarize("r", _experiment(), results)
    backward = summarize("r", _experiment(), results[::-1])
    assert forward.variants == backward.variants
    assert forward.comparisons == backward.comparisons


def test_repeated_task_runs_are_not_paired_by_input_order() -> None:
    results = [_result("A", "t1", i < 2) for i in range(4)]  # same task and repetition x4
    results += [_result("B", "t1", True) for _ in range(4)]
    comparison = summarize("r", _experiment(), results).comparisons["task_success"]
    assert comparison.method == "unpaired" and comparison.p_value is None
