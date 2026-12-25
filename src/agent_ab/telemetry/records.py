"""Run-level records persisted next to traces: one RunInfo per run, one TaskRunResult per trace."""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any

from pydantic import Field

from agent_ab.schemas.common import StrictBaseModel


class RunStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class RunKind(str, Enum):
    EXPERIMENT = "experiment"
    PLAYGROUND = "playground"


class RunInfo(StrictBaseModel):
    run_id: str
    kind: RunKind = RunKind.EXPERIMENT
    experiment: str
    experiment_path: str | None = None
    started_at: datetime
    ended_at: datetime | None = None
    status: RunStatus = RunStatus.RUNNING
    error: str | None = None
    variants: dict[str, str] = Field(default_factory=dict, description="variant id -> label")
    task_ids: list[str] = Field(default_factory=list)
    repetitions: int = Field(default=1, ge=1)
    planned_task_runs: int = Field(default=0, ge=0)
    metadata: dict[str, Any] = Field(default_factory=dict)


class ValidatorResult(StrictBaseModel):
    type: str
    path: str | None = None
    outcome: str
    detail: str | None = None


class MetricScore(StrictBaseModel):
    """Score of one evaluator metric on one task run. ``value`` is None when not computed."""

    value: float | None = None
    passed: bool | None = None
    reason: str | None = None
    skipped: str | None = None
    error: str | None = None


class TaskRunResult(StrictBaseModel):
    """Outcome of one variant x task x repetition. ``trace_id`` links to its Trace."""

    run_id: str
    trace_id: str
    variant: str
    variant_label: str | None = None
    task_id: str
    repetition: int = Field(default=1, ge=1)
    task_success: bool
    validator_pass_rate: float | None = Field(default=None, ge=0.0, le=1.0)
    validators: list[ValidatorResult] = Field(default_factory=list)
    latency_ms: float = Field(..., ge=0)
    step_count: int = Field(default=0, ge=0)
    tool_call_count: int = Field(default=0, ge=0)
    tool_error_count: int = Field(default=0, ge=0)
    forbidden_tool_calls: int = Field(default=0, ge=0)
    safety_violations: int = Field(default=0, ge=0)
    safety_notes: list[str] = Field(default_factory=list)
    input_tokens: int | None = Field(default=None, ge=0)
    output_tokens: int | None = Field(default=None, ge=0)
    exit_code: int | None = None
    timed_out: bool = False
    error: str | None = None
    model: str | None = None
    prompt_object: str | None = None
    final_output: str | None = None
    metric_scores: dict[str, MetricScore] = Field(
        default_factory=dict, description="deepeval.* and custom.* scores, by metric name"
    )


class MetricValue(StrictBaseModel):
    name: str
    value: float | None
    n: int = Field(default=0, ge=0)
    direction: str | None = None
    unit: str | None = None
    source: str | None = None
    errors: int = Field(default=0, ge=0, description="task runs where the evaluator failed")


class GateResult(StrictBaseModel):
    metric: str
    threshold: float
    direction: str
    value: float | None
    passed: bool


class VariantSummary(StrictBaseModel):
    variant: str
    label: str | None = None
    task_runs: int = Field(default=0, ge=0)
    metrics: dict[str, MetricValue] = Field(default_factory=dict)
    gates: list[GateResult] = Field(default_factory=list)
    gates_passed: bool = True


class RunSummary(StrictBaseModel):
    run_id: str
    experiment: str
    primary_metric: str
    baseline_variant: str | None = None
    candidate_variant: str | None = None
    variants: dict[str, VariantSummary] = Field(default_factory=dict)
    primary_delta: float | None = Field(
        default=None, description="candidate minus baseline on the primary metric"
    )
