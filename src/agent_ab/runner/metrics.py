"""Compute registry metrics from task-run results and evaluate an experiment's gates.

Registry metrics that can be derived from validators, spans, and timings are computed here.
deepeval.* and custom.* metrics are scored per task run by the evaluators and averaged here.
Every other selected metric is reported with ``value=None`` so the UI can show it as not
computed instead of inventing a number.
"""

from __future__ import annotations

import statistics
import zlib
from collections import defaultdict

from agent_ab.runner.stats import (
    bootstrap_diff_ci,
    bootstrap_mean_ci,
    mcnemar_exact_p,
    straddles,
)
from agent_ab.schemas.experiment import ExperimentConfig
from agent_ab.schemas.metrics import MetricDirection
from agent_ab.telemetry.records import (
    GateResult,
    MetricComparison,
    MetricValue,
    RunSummary,
    TaskRunResult,
    VariantSummary,
)

COMPUTED_METRICS = {
    "task_success",
    "validator_pass_rate",
    "tool_success",
    "forbidden_tool_calls",
    "latency_ms",
    "step_count",
    "token_count",
    "stochastic_success_rate",
    "stochastic_stddev",
    "safety_violation_count",
}


def _text(value: object) -> str:
    """Enum or plain string (StrictBaseModel stores enum values) as its string value."""

    return str(getattr(value, "value", value))


def _mean(values: list[float]) -> float | None:
    return statistics.fmean(values) if values else None


# (task_id, repetition, occurrence): one task run of one variant. occurrence tells apart
# results that share a task and repetition, so none is silently dropped.
RunKey = tuple[str, int, int]


def per_run_values(results: list[TaskRunResult]) -> dict[str, dict[RunKey, float]]:
    """Each per-run metric's value for each task run that has one."""

    out: dict[str, dict[RunKey, float]] = defaultdict(dict)
    seen: dict[tuple[str, int], int] = defaultdict(int)
    for r in results:
        occurrence = seen[(r.task_id, r.repetition)]
        seen[(r.task_id, r.repetition)] += 1
        key = (r.task_id, r.repetition, occurrence)
        out["task_success"][key] = float(r.task_success)
        if r.validator_pass_rate is not None:
            out["validator_pass_rate"][key] = r.validator_pass_rate
        if r.tool_call_count > 0:
            out["tool_success"][key] = 1 - r.tool_error_count / r.tool_call_count
        out["latency_ms"][key] = r.latency_ms
        out["step_count"][key] = float(r.step_count)
        if r.input_tokens is not None or r.output_tokens is not None:
            out["token_count"][key] = float((r.input_tokens or 0) + (r.output_tokens or 0))
        out["forbidden_tool_calls"][key] = float(r.forbidden_tool_calls)
        out["safety_violation_count"][key] = float(r.safety_violations)
        for name, score in r.metric_scores.items():
            if score.value is not None:
                out[name][key] = score.value
    return out


def _seed(base: int, *parts: str) -> int:
    """A per-metric seed that, unlike hash(), is the same in every Python process."""

    return base ^ zlib.crc32("/".join(parts).encode())


def variant_metrics(
    results: list[TaskRunResult], confidence: float = 0.95, seed: int = 0
) -> dict[str, MetricValue]:
    def metric(name: str, values: list[float], errors: int = 0) -> MetricValue:
        ci = bootstrap_mean_ci(values, confidence, _seed(seed, name))
        return MetricValue(
            name=name,
            value=_mean(values),
            n=len(values),
            errors=errors,
            ci_low=ci[0] if ci else None,
            ci_high=ci[1] if ci else None,
        )

    values = per_run_values(results)
    errors: dict[str, int] = defaultdict(int)
    for r in results:
        for name, score in r.metric_scores.items():
            if score.error:
                errors[name] += 1
    names = [
        "task_success",
        "validator_pass_rate",
        "tool_success",
        "latency_ms",
        "step_count",
        "token_count",
        "forbidden_tool_calls",
        "safety_violation_count",
        *sorted({*values, *errors} - set(COMPUTED_METRICS)),
    ]
    metrics = {name: metric(name, list(values[name].values()), errors[name]) for name in names}

    # Aggregates over tasks, not per task run: reported without an interval.
    by_task: dict[str, list[float]] = defaultdict(list)
    for r in results:
        by_task[r.task_id].append(float(r.task_success))
    per_task_rates = [statistics.fmean(v) for v in by_task.values()]
    metrics["stochastic_success_rate"] = MetricValue(
        name="stochastic_success_rate", value=_mean(per_task_rates), n=len(per_task_rates)
    )
    spreads = [statistics.pstdev(v) for v in by_task.values() if len(v) > 1]
    metrics["stochastic_stddev"] = MetricValue(
        name="stochastic_stddev", value=_mean(spreads), n=len(spreads)
    )
    return metrics


def _gate_passes(direction: str, value: float | None, threshold: float) -> bool:
    if value is None:
        return False
    if direction == MetricDirection.MINIMIZE:
        return value <= threshold
    return value >= threshold


def evaluate_gate(
    name: str, threshold: float, direction: str, metric: MetricValue, min_n: int, confidence: float
) -> GateResult:
    """pass / fail on the mean, unless the data can't support either answer."""

    status: str
    reason: str | None = None
    interval = (
        (metric.ci_low, metric.ci_high)
        if metric.ci_low is not None and metric.ci_high is not None
        else None
    )
    if metric.value is None:
        status, reason = "inconclusive", "not computed for this run"
    elif metric.n < min_n:
        status, reason = "inconclusive", f"n={metric.n} is below gate_min_n={min_n}"
    elif straddles(interval, threshold):
        status = "inconclusive"
        reason = (
            f"{confidence:.0%} interval [{interval[0]:.3g}, {interval[1]:.3g}] "
            f"includes the threshold"
        )
    else:
        status = "pass" if _gate_passes(direction, metric.value, threshold) else "fail"
    return GateResult(
        metric=name,
        threshold=threshold,
        direction=direction,
        value=metric.value,
        passed=status == "pass",
        status=status,
        n=metric.n,
        reason=reason,
    )


def compare(
    name: str,
    baseline: dict[RunKey, float],
    candidate: dict[RunKey, float],
    confidence: float,
    seed: int,
) -> MetricComparison:
    """Candidate minus baseline. Paired when both sides ran the same task runs."""

    if not baseline or not candidate:
        return MetricComparison(metric=name)
    delta = statistics.fmean(candidate.values()) - statistics.fmean(baseline.values())
    keys = sorted(set(baseline) & set(candidate))
    # A repeated (task, repetition) has no natural partner on the other side; pairing it by
    # input order would be arbitrary, so such runs are compared as independent groups.
    unique = all(k[2] == 0 for k in (*baseline, *candidate))
    if unique and len(keys) == len(baseline) == len(candidate):
        diffs = [candidate[k] - baseline[k] for k in keys]
        ci = bootstrap_mean_ci(diffs, confidence, _seed(seed, "delta", name))
        p_value = None
        if name == "task_success":
            baseline_only = sum(1 for k in keys if baseline[k] > candidate[k])
            candidate_only = sum(1 for k in keys if candidate[k] > baseline[k])
            p_value = mcnemar_exact_p(baseline_only, candidate_only)
        method, n_pairs = "paired", len(keys)
    else:
        ci = bootstrap_diff_ci(
            list(baseline.values()),
            list(candidate.values()),
            confidence,
            _seed(seed, "delta", name),
        )
        p_value, method, n_pairs = None, "unpaired", len(keys)
    return MetricComparison(
        metric=name,
        delta=delta,
        ci_low=ci[0] if ci else None,
        ci_high=ci[1] if ci else None,
        method=method,
        n_pairs=n_pairs,
        p_value=p_value,
    )


def summarize(
    run_id: str, experiment: ExperimentConfig, results: list[TaskRunResult]
) -> RunSummary:
    selection = experiment.metrics
    selected = [selection.primary, *selection.secondary]
    confidence = selection.confidence
    seed = experiment.seed or 0
    by_variant: dict[str, list[TaskRunResult]] = defaultdict(list)
    for r in results:
        by_variant[r.variant].append(r)

    variants: dict[str, VariantSummary] = {}
    for variant_id in experiment.agents:
        rows = by_variant.get(variant_id, [])
        computed = variant_metrics(rows, confidence, _seed(seed, variant_id))
        metrics = {}
        for name in selected:
            value = computed.get(name, MetricValue(name=name, value=None, n=0))
            spec = selection.spec(name)
            if spec is not None:
                value = value.model_copy(
                    update={
                        "direction": _text(spec.direction),
                        "unit": spec.unit,
                        "source": _text(spec.source),
                    }
                )
            metrics[name] = value
        gates = []
        for name, threshold in selection.required_gates.items():
            spec = selection.spec(name)
            direction = _text(spec.direction if spec else MetricDirection.MAXIMIZE)
            metric = metrics.get(name, computed.get(name, MetricValue(name=name, value=None)))
            gates.append(
                evaluate_gate(name, threshold, direction, metric, selection.gate_min_n, confidence)
            )
        statuses = {g.status for g in gates}
        status = (
            "fail"
            if "fail" in statuses
            else "inconclusive"
            if "inconclusive" in statuses
            else "pass"
        )
        variants[variant_id] = VariantSummary(
            variant=variant_id,
            label=experiment.agents[variant_id].label,
            task_runs=len(rows),
            metrics=metrics,
            gates=gates,
            gates_passed=status == "pass",
            gates_status=status,
        )

    baseline = experiment.baseline.primary_variant
    candidate = experiment.baseline.candidate_variant
    delta = None
    comparisons: dict[str, MetricComparison] = {}
    if baseline in variants and candidate in variants:
        b = variants[baseline].metrics.get(selection.primary)
        c = variants[candidate].metrics.get(selection.primary)
        if b and c and b.value is not None and c.value is not None:
            delta = c.value - b.value
        b_runs = per_run_values(by_variant.get(baseline, []))
        c_runs = per_run_values(by_variant.get(candidate, []))
        for name in selected:
            if name in b_runs or name in c_runs:
                comparisons[name] = compare(
                    name, b_runs.get(name, {}), c_runs.get(name, {}), confidence, seed
                )
            else:  # aggregate metrics: delta of the shown values, no interval
                bv, cv = variants[baseline].metrics[name], variants[candidate].metrics[name]
                comparisons[name] = MetricComparison(
                    metric=name,
                    delta=cv.value - bv.value
                    if cv.value is not None and bv.value is not None
                    else None,
                )
    return RunSummary(
        run_id=run_id,
        experiment=experiment.name,
        primary_metric=selection.primary,
        baseline_variant=baseline,
        candidate_variant=candidate,
        variants=variants,
        primary_delta=delta,
        confidence=confidence,
        comparisons=comparisons,
    )
