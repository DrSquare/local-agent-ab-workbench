"""Compute registry metrics from task-run results and evaluate an experiment's gates.

Registry metrics that can be derived from validators, spans, and timings are computed here.
deepeval.* and custom.* metrics are scored per task run by the evaluators and averaged here.
Every other selected metric is reported with ``value=None`` so the UI can show it as not
computed instead of inventing a number.
"""

from __future__ import annotations

import statistics
from collections import defaultdict

from agent_ab.schemas.experiment import ExperimentConfig
from agent_ab.schemas.metrics import MetricDirection
from agent_ab.telemetry.records import (
    GateResult,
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


def variant_metrics(results: list[TaskRunResult]) -> dict[str, MetricValue]:
    def metric(name: str, values: list[float]) -> MetricValue:
        return MetricValue(name=name, value=_mean(values), n=len(values))

    metrics = {
        "task_success": metric("task_success", [float(r.task_success) for r in results]),
        "validator_pass_rate": metric(
            "validator_pass_rate",
            [r.validator_pass_rate for r in results if r.validator_pass_rate is not None],
        ),
        "tool_success": metric(
            "tool_success",
            [1 - r.tool_error_count / r.tool_call_count for r in results if r.tool_call_count > 0],
        ),
        "latency_ms": metric("latency_ms", [r.latency_ms for r in results]),
        "step_count": metric("step_count", [float(r.step_count) for r in results]),
        "token_count": metric(
            "token_count",
            [
                float((r.input_tokens or 0) + (r.output_tokens or 0))
                for r in results
                if r.input_tokens is not None or r.output_tokens is not None
            ],
        ),
    }
    forbidden = [float(r.forbidden_tool_calls) for r in results]
    violations = [float(r.safety_violations) for r in results]
    metrics["forbidden_tool_calls"] = metric("forbidden_tool_calls", forbidden)
    metrics["safety_violation_count"] = metric("safety_violation_count", violations)

    evaluated: dict[str, list[float]] = defaultdict(list)
    errors: dict[str, int] = defaultdict(int)
    for r in results:
        for name, score in r.metric_scores.items():
            if score.value is not None:
                evaluated[name].append(score.value)
            if score.error:
                errors[name] += 1
    for name in {*evaluated, *errors}:
        metrics[name] = MetricValue(
            name=name, value=_mean(evaluated[name]), n=len(evaluated[name]), errors=errors[name]
        )

    by_task: dict[str, list[float]] = defaultdict(list)
    for r in results:
        by_task[r.task_id].append(float(r.task_success))
    per_task_rates = [statistics.fmean(v) for v in by_task.values()]
    metrics["stochastic_success_rate"] = metric("stochastic_success_rate", per_task_rates)
    spreads = [statistics.pstdev(v) for v in by_task.values() if len(v) > 1]
    metrics["stochastic_stddev"] = metric("stochastic_stddev", spreads)
    return metrics


def _gate_passes(direction: str, value: float | None, threshold: float) -> bool:
    if value is None:
        return False
    if direction == MetricDirection.MINIMIZE:
        return value <= threshold
    return value >= threshold


def summarize(
    run_id: str, experiment: ExperimentConfig, results: list[TaskRunResult]
) -> RunSummary:
    selection = experiment.metrics
    selected = [selection.primary, *selection.secondary]
    by_variant: dict[str, list[TaskRunResult]] = defaultdict(list)
    for r in results:
        by_variant[r.variant].append(r)

    variants: dict[str, VariantSummary] = {}
    for variant_id in experiment.agents:
        rows = by_variant.get(variant_id, [])
        computed = variant_metrics(rows)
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
            direction = spec.direction if spec else MetricDirection.MAXIMIZE
            value = metrics.get(name, computed.get(name, MetricValue(name=name, value=None))).value
            gates.append(
                GateResult(
                    metric=name,
                    threshold=threshold,
                    direction=_text(direction),
                    value=value,
                    passed=_gate_passes(direction, value, threshold),
                )
            )
        variants[variant_id] = VariantSummary(
            variant=variant_id,
            label=experiment.agents[variant_id].label,
            task_runs=len(rows),
            metrics=metrics,
            gates=gates,
            gates_passed=all(g.passed for g in gates),
        )

    baseline = experiment.baseline.primary_variant
    candidate = experiment.baseline.candidate_variant
    delta = None
    if baseline in variants and candidate in variants:
        b = variants[baseline].metrics.get(selection.primary)
        c = variants[candidate].metrics.get(selection.primary)
        if b and c and b.value is not None and c.value is not None:
            delta = c.value - b.value
    return RunSummary(
        run_id=run_id,
        experiment=experiment.name,
        primary_metric=selection.primary,
        baseline_variant=baseline,
        candidate_variant=candidate,
        variants=variants,
        primary_delta=delta,
    )
