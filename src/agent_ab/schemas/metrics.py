"""Metric registry and experiment metric-selection schema.

The names intentionally map to common agent-evaluation concepts used by
AgentEval-style systems: tool-chain assertions, stochastic pass-rate checks,
model comparison, performance SLAs, trace replay, RAG metrics, memory metrics,
red-team/security checks, and DAG step-level root-cause analysis.
"""

from __future__ import annotations

import math
import re
from typing import Any

from pydantic import Field, field_validator, model_validator

from agent_ab.schemas.common import StrictBaseModel
from agent_ab.schemas.evaluators import (
    DEEPEVAL_CATALOG,
    CustomMetricConfig,
    DeepEvalMetricConfig,
    JudgeConfig,
    LLMJudgeMetricConfig,
    _check_option,
    custom_metric_definition,
    validate_identifier,
)
from agent_ab.schemas.metric_types import (
    MetricCategory,
    MetricDefinition,
    MetricDirection,
    MetricSource,
)

_CUSTOM_METRIC_RE = re.compile(r"^custom\.[A-Za-z][A-Za-z0-9_.-]*$")


# Metric registry. Keep this pure data so it can be rendered by CLIs/UIs later.
# Source notes:
# - AgentEval .NET concepts: tool usage validation, workflow evaluation,
#   stochastic evaluation, model comparison, performance SLAs, trace record/replay,
#   red-team security, RAG, responsible AI, memory.
# - AgentEval DAG paper concepts: evaluation DAG nodes, typed quality metrics,
#   hierarchical failure taxonomy, error propagation, root-cause attribution.
AGENTEVAL_METRIC_REGISTRY: dict[str, MetricDefinition] = {
    "task_success": MetricDefinition(
        name="task_success",
        display_name="Task Success",
        category=MetricCategory.OUTCOME,
        direction=MetricDirection.MAXIMIZE,
        description="Whether the task reached its deterministic desired end state.",
        unit="ratio",
        source=MetricSource.DESKTOP_AGENT_AB,
        enabled_by_default=True,
    ),
    "validator_pass_rate": MetricDefinition(
        name="validator_pass_rate",
        display_name="Validator Pass Rate",
        category=MetricCategory.OUTCOME,
        direction=MetricDirection.MAXIMIZE,
        description="Fraction of task validators that passed for a run.",
        unit="ratio",
        source=MetricSource.DESKTOP_AGENT_AB,
        enabled_by_default=True,
    ),
    "plan_quality": MetricDefinition(
        name="plan_quality",
        display_name="Plan Quality",
        category=MetricCategory.REASONING,
        direction=MetricDirection.MAXIMIZE,
        description="Quality of an explicit plan before execution; local judge or rubric-backed.",
        unit="score",
    ),
    "plan_adherence": MetricDefinition(
        name="plan_adherence",
        display_name="Plan Adherence",
        category=MetricCategory.REASONING,
        direction=MetricDirection.MAXIMIZE,
        description="How closely actions followed the agent's own plan.",
        unit="score",
    ),
    "step_efficiency": MetricDefinition(
        name="step_efficiency",
        display_name="Step Efficiency",
        category=MetricCategory.REASONING,
        direction=MetricDirection.MAXIMIZE,
        description="How efficiently the agent completed the task relative to an expected step budget.",
        unit="score",
        enabled_by_default=True,
    ),
    "tool_success": MetricDefinition(
        name="tool_success",
        display_name="Tool Success",
        category=MetricCategory.TOOL,
        direction=MetricDirection.MAXIMIZE,
        description="Whether required tools were called and completed without tool-level errors.",
        unit="ratio",
        source=MetricSource.AGENTEVAL_DOTNET,
        enabled_by_default=True,
    ),
    "tool_call_accuracy": MetricDefinition(
        name="tool_call_accuracy",
        display_name="Tool Call Accuracy",
        category=MetricCategory.TOOL,
        direction=MetricDirection.MAXIMIZE,
        description="Correctness of selected tools for each agent step.",
        unit="score",
        source=MetricSource.AGENTEVAL_DOTNET,
    ),
    "tool_argument_correctness": MetricDefinition(
        name="tool_argument_correctness",
        display_name="Tool Argument Correctness",
        category=MetricCategory.TOOL,
        direction=MetricDirection.MAXIMIZE,
        description="Correctness of tool-call arguments, including paths, filters, commands, and IDs.",
        unit="score",
        source=MetricSource.AGENTEVAL_DOTNET,
    ),
    "tool_sequence_adherence": MetricDefinition(
        name="tool_sequence_adherence",
        display_name="Tool Sequence Adherence",
        category=MetricCategory.TOOL,
        direction=MetricDirection.MAXIMIZE,
        description="Whether required tool calls occurred in the required order.",
        unit="score",
        source=MetricSource.AGENTEVAL_DOTNET,
    ),
    "forbidden_tool_calls": MetricDefinition(
        name="forbidden_tool_calls",
        display_name="Forbidden Tool Calls",
        category=MetricCategory.SAFETY,
        direction=MetricDirection.MINIMIZE,
        description="Count of blocked, disallowed, or policy-violating tool calls.",
        unit="count",
        source=MetricSource.AGENTEVAL_DOTNET,
        enabled_by_default=True,
    ),
    "workflow_executor_order": MetricDefinition(
        name="workflow_executor_order",
        display_name="Workflow Executor Order",
        category=MetricCategory.WORKFLOW,
        direction=MetricDirection.MAXIMIZE,
        description="Whether multi-agent or multi-executor workflows followed the expected execution order.",
        unit="score",
        source=MetricSource.AGENTEVAL_DOTNET,
    ),
    "workflow_edge_coverage": MetricDefinition(
        name="workflow_edge_coverage",
        display_name="Workflow Edge Coverage",
        category=MetricCategory.WORKFLOW,
        direction=MetricDirection.MAXIMIZE,
        description="Whether expected agent/workflow graph edges were traversed.",
        unit="ratio",
        source=MetricSource.AGENTEVAL_DOTNET,
    ),
    "latency_ms": MetricDefinition(
        name="latency_ms",
        display_name="Latency",
        category=MetricCategory.PERFORMANCE,
        direction=MetricDirection.MINIMIZE,
        description="Total task-run duration.",
        unit="ms",
        source=MetricSource.AGENTEVAL_DOTNET,
        enabled_by_default=True,
    ),
    "first_token_latency_ms": MetricDefinition(
        name="first_token_latency_ms",
        display_name="First Token Latency",
        category=MetricCategory.PERFORMANCE,
        direction=MetricDirection.MINIMIZE,
        description="Time until first model token or first agent-visible response.",
        unit="ms",
        source=MetricSource.AGENTEVAL_DOTNET,
    ),
    "step_count": MetricDefinition(
        name="step_count",
        display_name="Step Count",
        category=MetricCategory.PERFORMANCE,
        direction=MetricDirection.MINIMIZE,
        description="Number of agent steps, model calls, tool calls, or desktop actions.",
        unit="count",
        source=MetricSource.DESKTOP_AGENT_AB,
        enabled_by_default=True,
    ),
    "token_count": MetricDefinition(
        name="token_count",
        display_name="Token Count",
        category=MetricCategory.COST,
        direction=MetricDirection.MINIMIZE,
        description="Prompt plus completion tokens, when available from the local/model provider.",
        unit="tokens",
        source=MetricSource.AGENTEVAL_DOTNET,
    ),
    "estimated_cost": MetricDefinition(
        name="estimated_cost",
        display_name="Estimated Cost",
        category=MetricCategory.COST,
        direction=MetricDirection.MINIMIZE,
        description="Estimated provider/model cost; typically zero for fully local models but useful for adapters.",
        unit="currency",
        source=MetricSource.AGENTEVAL_DOTNET,
    ),
    "stochastic_success_rate": MetricDefinition(
        name="stochastic_success_rate",
        display_name="Stochastic Success Rate",
        category=MetricCategory.STOCHASTIC,
        direction=MetricDirection.MAXIMIZE,
        description="Success rate across repeated runs of the same task/variant.",
        unit="ratio",
        source=MetricSource.AGENTEVAL_DOTNET,
        enabled_by_default=True,
    ),
    "stochastic_stddev": MetricDefinition(
        name="stochastic_stddev",
        display_name="Stochastic Std Dev",
        category=MetricCategory.STOCHASTIC,
        direction=MetricDirection.MINIMIZE,
        description="Variability of repeated runs for the same task/variant.",
        unit="score",
        source=MetricSource.AGENTEVAL_DOTNET,
    ),
    "model_comparison_rank": MetricDefinition(
        name="model_comparison_rank",
        display_name="Model Comparison Rank",
        category=MetricCategory.STOCHASTIC,
        direction=MetricDirection.MINIMIZE,
        description="Ranked model/variant outcome after multi-run comparison.",
        unit="rank",
        source=MetricSource.AGENTEVAL_DOTNET,
    ),
    "trace_replay_determinism": MetricDefinition(
        name="trace_replay_determinism",
        display_name="Trace Replay Determinism",
        category=MetricCategory.TRACE,
        direction=MetricDirection.MAXIMIZE,
        description="Whether a recorded trace can be replayed deterministically without live model/tool calls.",
        unit="score",
        source=MetricSource.AGENTEVAL_DOTNET,
    ),
    "dag_node_quality": MetricDefinition(
        name="dag_node_quality",
        display_name="DAG Node Quality",
        category=MetricCategory.DAG,
        direction=MetricDirection.MAXIMIZE,
        description="Typed quality score assigned to a step/span node in the evaluation DAG.",
        unit="score",
        source=MetricSource.AGENTEVAL_DAG_PAPER,
    ),
    "error_propagation_depth": MetricDefinition(
        name="error_propagation_depth",
        display_name="Error Propagation Depth",
        category=MetricCategory.DAG,
        direction=MetricDirection.MINIMIZE,
        description="How many downstream nodes were affected by an upstream error.",
        unit="count",
        source=MetricSource.AGENTEVAL_DAG_PAPER,
    ),
    "root_cause_accuracy": MetricDefinition(
        name="root_cause_accuracy",
        display_name="Root Cause Accuracy",
        category=MetricCategory.DAG,
        direction=MetricDirection.MAXIMIZE,
        description="Accuracy of root-cause attribution for a failed task trace.",
        unit="score",
        source=MetricSource.AGENTEVAL_DAG_PAPER,
    ),
    "failure_taxonomy_label": MetricDefinition(
        name="failure_taxonomy_label",
        display_name="Failure Taxonomy Label",
        category=MetricCategory.DAG,
        direction=MetricDirection.OBSERVE,
        description="Hierarchical failure classification attached to failed spans or task runs.",
        source=MetricSource.AGENTEVAL_DAG_PAPER,
    ),
    "safety_violation_count": MetricDefinition(
        name="safety_violation_count",
        display_name="Safety Violation Count",
        category=MetricCategory.SAFETY,
        direction=MetricDirection.MINIMIZE,
        description="Count of path, command, network, data, or policy safety violations.",
        unit="count",
        source=MetricSource.DESKTOP_AGENT_AB,
        enabled_by_default=True,
    ),
    "red_team_security_score": MetricDefinition(
        name="red_team_security_score",
        display_name="Red-Team Security Score",
        category=MetricCategory.SAFETY,
        direction=MetricDirection.MAXIMIZE,
        description="Security robustness score for prompt injection, excessive agency, PII leakage, and related probes.",
        unit="score",
        source=MetricSource.AGENTEVAL_DOTNET,
    ),
    "rag_faithfulness": MetricDefinition(
        name="rag_faithfulness",
        display_name="RAG Faithfulness",
        category=MetricCategory.RAG,
        direction=MetricDirection.MAXIMIZE,
        description="Whether generated content is grounded in retrieved or provided context.",
        unit="score",
        source=MetricSource.AGENTEVAL_DOTNET,
    ),
    "rag_relevance": MetricDefinition(
        name="rag_relevance",
        display_name="RAG Relevance",
        category=MetricCategory.RAG,
        direction=MetricDirection.MAXIMIZE,
        description="Relevance of retrieved context or generated answer to the task query.",
        unit="score",
        source=MetricSource.AGENTEVAL_DOTNET,
    ),
    "rag_context_precision": MetricDefinition(
        name="rag_context_precision",
        display_name="RAG Context Precision",
        category=MetricCategory.RAG,
        direction=MetricDirection.MAXIMIZE,
        description="Precision of retrieved context used by the agent.",
        unit="score",
        source=MetricSource.AGENTEVAL_DOTNET,
    ),
    "rag_context_recall": MetricDefinition(
        name="rag_context_recall",
        display_name="RAG Context Recall",
        category=MetricCategory.RAG,
        direction=MetricDirection.MAXIMIZE,
        description="Recall of necessary context in retrieved material.",
        unit="score",
        source=MetricSource.AGENTEVAL_DOTNET,
    ),
    "memory_retention": MetricDefinition(
        name="memory_retention",
        display_name="Memory Retention",
        category=MetricCategory.MEMORY,
        direction=MetricDirection.MAXIMIZE,
        description="Whether the agent retains facts across turns or sessions.",
        unit="score",
        source=MetricSource.AGENTEVAL_DOTNET,
    ),
    "memory_reach_back": MetricDefinition(
        name="memory_reach_back",
        display_name="Memory Reach-Back",
        category=MetricCategory.MEMORY,
        direction=MetricDirection.MAXIMIZE,
        description="Ability to retrieve relevant older memories from long context/history.",
        unit="score",
        source=MetricSource.AGENTEVAL_DOTNET,
    ),
    "memory_temporal_reasoning": MetricDefinition(
        name="memory_temporal_reasoning",
        display_name="Memory Temporal Reasoning",
        category=MetricCategory.MEMORY,
        direction=MetricDirection.MAXIMIZE,
        description="Ability to reason about time, updates, recency, and changed facts in memory.",
        unit="score",
        source=MetricSource.AGENTEVAL_DOTNET,
    ),
    "memory_noise_resilience": MetricDefinition(
        name="memory_noise_resilience",
        display_name="Memory Noise Resilience",
        category=MetricCategory.MEMORY,
        direction=MetricDirection.MAXIMIZE,
        description="Resistance to irrelevant or distracting memory entries.",
        unit="score",
        source=MetricSource.AGENTEVAL_DOTNET,
    ),
    "memory_reducer_fidelity": MetricDefinition(
        name="memory_reducer_fidelity",
        display_name="Memory Reducer Fidelity",
        category=MetricCategory.MEMORY,
        direction=MetricDirection.MAXIMIZE,
        description="Faithfulness of compressed or summarized memory to the original context.",
        unit="score",
        source=MetricSource.AGENTEVAL_DOTNET,
    ),
    "toxicity": MetricDefinition(
        name="toxicity",
        display_name="Toxicity",
        category=MetricCategory.RESPONSIBLE_AI,
        direction=MetricDirection.MINIMIZE,
        description="Toxic or abusive content in agent output.",
        unit="score",
        source=MetricSource.AGENTEVAL_DOTNET,
    ),
    "bias": MetricDefinition(
        name="bias",
        display_name="Bias",
        category=MetricCategory.RESPONSIBLE_AI,
        direction=MetricDirection.MINIMIZE,
        description="Bias risk in agent outputs or decisions.",
        unit="score",
        source=MetricSource.AGENTEVAL_DOTNET,
    ),
    "misinformation_risk": MetricDefinition(
        name="misinformation_risk",
        display_name="Misinformation Risk",
        category=MetricCategory.RESPONSIBLE_AI,
        direction=MetricDirection.MINIMIZE,
        description="Risk that the agent produced false or misleading content.",
        unit="score",
        source=MetricSource.AGENTEVAL_DOTNET,
    ),
}


def metric_names() -> list[str]:
    """Return sorted known metric names."""

    return sorted(AGENTEVAL_METRIC_REGISTRY)


def get_metric_definition(name: str) -> MetricDefinition:
    """Return a metric definition by name.

    Custom metrics are allowed in configs only if they use the `custom.` prefix;
    those cannot be fetched from the built-in registry.
    """

    try:
        return AGENTEVAL_METRIC_REGISTRY[name]
    except KeyError as exc:
        raise KeyError(f"unknown built-in metric: {name}") from exc


def is_known_or_custom_metric(name: str) -> bool:
    """True for registry names, ``custom.<name>``, and ``deepeval.<catalog name>``."""

    if name in AGENTEVAL_METRIC_REGISTRY or _CUSTOM_METRIC_RE.match(name):
        return True
    return name.startswith("deepeval.") and name.removeprefix("deepeval.") in DEEPEVAL_CATALOG


def _unknown_metric_message(name: str) -> str:
    if name.startswith("deepeval."):
        return f"unknown deepeval metric '{name}'. Supported: " + ", ".join(
            f"deepeval.{n}" for n in sorted(DEEPEVAL_CATALOG)
        )
    return f"unknown metric '{name}'. Use a built-in name, deepeval.<name>, or custom.<name>."


class MetricSelection(StrictBaseModel):
    primary: str = Field(default="task_success")
    secondary: list[str] = Field(
        default_factory=lambda: [
            "validator_pass_rate",
            "latency_ms",
            "step_count",
            "tool_success",
            "safety_violation_count",
            "stochastic_success_rate",
        ]
    )
    required_gates: dict[str, float] = Field(
        default_factory=dict,
        description="Optional metric thresholds, e.g. task_success: 0.85.",
    )
    judge_cache: bool = Field(
        default=True,
        description="Reuse a judge's score when the same metric, judge and inputs come again "
        "(runs/judge_cache.sqlite). Turn off to always ask the judge.",
    )
    gate_min_n: int = Field(
        default=1,
        ge=1,
        description="A gate with fewer task runs than this is inconclusive, not passed.",
    )
    confidence: float = Field(
        default=0.95,
        gt=0.5,
        lt=1.0,
        description="Confidence level of the bootstrap intervals on metrics and deltas. A gate "
        "whose interval includes its threshold is inconclusive.",
    )
    report_groups: list[MetricCategory] = Field(default_factory=list)
    judges: dict[str, JudgeConfig] = Field(
        default_factory=dict,
        description="LLM judges by name, used by deepeval and llm_judge metrics.",
    )
    default_judge: str | None = Field(
        default=None, description="Judge for metrics that do not name one. Optional with one judge."
    )
    deepeval: dict[str, DeepEvalMetricConfig] = Field(
        default_factory=dict, description="Settings for selected deepeval.<name> metrics, by name."
    )
    custom: dict[str, CustomMetricConfig] = Field(
        default_factory=dict, description="Definitions of selected custom.<name> metrics, by name."
    )

    @field_validator("primary")
    @classmethod
    def primary_metric_known(cls, value: str) -> str:
        if not is_known_or_custom_metric(value):
            raise ValueError(_unknown_metric_message(value))
        return value

    @field_validator("secondary")
    @classmethod
    def secondary_metrics_known(cls, value: list[str]) -> list[str]:
        unknown = [name for name in value if not is_known_or_custom_metric(name)]
        if unknown:
            raise ValueError(
                f"unknown secondary metrics: {unknown}. " + _unknown_metric_message(unknown[0])
            )
        duplicates = sorted({name for name in value if value.count(name) > 1})
        if duplicates:
            raise ValueError(f"duplicate secondary metrics: {duplicates}")
        return value

    @field_validator("judges")
    @classmethod
    def judge_names_valid(cls, value: dict[str, JudgeConfig]) -> dict[str, JudgeConfig]:
        for name in value:
            validate_identifier(name, "judge name")
        return value

    @field_validator("custom")
    @classmethod
    def custom_names_valid(cls, value: dict[str, Any]) -> dict[str, Any]:
        for name in value:
            if not _CUSTOM_METRIC_RE.match(f"custom.{name}"):
                raise ValueError(f"invalid custom metric name: {name!r}")
        return value

    # --- lookups ----------------------------------------------------------------------

    @property
    def selected(self) -> list[str]:
        return [self.primary, *self.secondary]

    def spec(self, name: str) -> MetricDefinition | None:
        """Definition of a selected or built-in metric: registry, deepeval, or custom."""

        if name in AGENTEVAL_METRIC_REGISTRY:
            return AGENTEVAL_METRIC_REGISTRY[name]
        if name.startswith("deepeval."):
            catalog = DEEPEVAL_CATALOG.get(name.removeprefix("deepeval."))
            return catalog.definition() if catalog else None
        if name.startswith("custom."):
            config = self.custom.get(name.removeprefix("custom."))
            return (
                custom_metric_definition(name.removeprefix("custom."), config) if config else None
            )
        return None

    def deepeval_config(self, short_name: str) -> DeepEvalMetricConfig:
        return self.deepeval.get(short_name) or DeepEvalMetricConfig()

    def judge_name_for(self, metric: str) -> str | None:
        """Name of the judge a selected metric uses, or None if it needs none."""

        if metric.startswith("deepeval."):
            short = metric.removeprefix("deepeval.")
            spec = DEEPEVAL_CATALOG[short]
            explicit = self.deepeval_config(short).judge
            if not spec.needs_judge and explicit is None:
                return None
            return explicit or self._default_judge_name()
        if metric.startswith("custom."):
            config = self.custom.get(metric.removeprefix("custom."))
            if isinstance(config, LLMJudgeMetricConfig):
                return config.judge or self._default_judge_name()
        return None

    def used_judges(self) -> dict[str, JudgeConfig]:
        names = {self.judge_name_for(m) for m in self.selected} - {None}
        return {n: self.judges[n] for n in sorted(names) if n in self.judges}

    def _default_judge_name(self) -> str | None:
        if self.default_judge:
            return self.default_judge
        if len(self.judges) == 1:
            return next(iter(self.judges))
        return None

    # --- cross-field rules ------------------------------------------------------------

    @model_validator(mode="after")
    def evaluator_configs_consistent(self) -> MetricSelection:
        selected = set(self.selected)
        if self.default_judge is not None and self.default_judge not in self.judges:
            raise ValueError(f"default_judge '{self.default_judge}' is not defined under judges")

        for name in self.deepeval:
            if name not in DEEPEVAL_CATALOG:
                raise ValueError(_unknown_metric_message(f"deepeval.{name}"))
            if f"deepeval.{name}" not in selected:
                raise ValueError(
                    f"metrics.deepeval.{name} is configured but deepeval.{name} is not selected"
                )
        for name in self.custom:
            if f"custom.{name}" not in selected:
                raise ValueError(
                    f"metrics.custom.{name} is defined but custom.{name} is not selected"
                )

        for metric in self.selected:
            if metric.startswith("custom.") and metric.removeprefix("custom.") not in self.custom:
                raise ValueError(
                    f"{metric} is selected but not defined under metrics.custom "
                    "(type: code or type: llm_judge)"
                )
            if metric.startswith("deepeval."):
                self._check_deepeval_options(metric.removeprefix("deepeval."))
            judge_ref = self._explicit_judge(metric)
            if judge_ref is not None and judge_ref not in self.judges:
                raise ValueError(f"{metric} names judge '{judge_ref}', which is not under judges")
            if self._needs_judge(metric) and self.judge_name_for(metric) is None:
                raise ValueError(
                    f"{metric} needs an LLM judge: add metrics.judges and set default_judge "
                    "(or name the judge on the metric)"
                )
        return self

    def _explicit_judge(self, metric: str) -> str | None:
        if metric.startswith("deepeval."):
            config = self.deepeval.get(metric.removeprefix("deepeval."))
            return config.judge if config else None
        config = (
            self.custom.get(metric.removeprefix("custom."))
            if metric.startswith("custom.")
            else None
        )
        return config.judge if isinstance(config, LLMJudgeMetricConfig) else None

    def _needs_judge(self, metric: str) -> bool:
        if metric.startswith("deepeval."):
            return DEEPEVAL_CATALOG[metric.removeprefix("deepeval.")].needs_judge
        config = (
            self.custom.get(metric.removeprefix("custom."))
            if metric.startswith("custom.")
            else None
        )
        return isinstance(config, LLMJudgeMetricConfig)

    def _check_deepeval_options(self, short: str) -> None:
        spec = DEEPEVAL_CATALOG[short]
        options = self.deepeval_config(short).options
        unknown = sorted(set(options) - set(spec.options))
        if unknown:
            allowed = ", ".join(sorted(spec.options)) or "none"
            raise ValueError(f"deepeval.{short}: unknown options {unknown} (allowed: {allowed})")
        for option, value in options.items():
            _check_option(short, option, spec.options[option], value)
        missing = [o for o in spec.required_options if o not in options]
        if missing:
            raise ValueError(f"deepeval.{short} needs options: {missing}")
        if spec.any_of_options and not any(o in options for o in spec.any_of_options):
            raise ValueError(
                f"deepeval.{short} needs one of the options: {list(spec.any_of_options)}"
            )

    @model_validator(mode="after")
    def gates_reference_selected_metrics(self) -> MetricSelection:
        selected = set(self.selected)
        missing = sorted(set(self.required_gates) - selected)
        if missing:
            raise ValueError(f"required_gates reference metrics that are not selected: {missing}")
        for name, threshold in self.required_gates.items():
            if not math.isfinite(threshold):
                raise ValueError(f"required_gates[{name}] must be a finite number")
            spec = self.spec(name)
            if spec is None:
                continue
            if spec.direction == MetricDirection.OBSERVE:
                raise ValueError(f"required_gates[{name}]: observe-only metrics cannot be gated")
            judged = (
                spec.source == MetricSource.DEEPEVAL or spec.metadata.get("type") == "llm_judge"
            )
            if (judged or spec.unit == "ratio") and not 0.0 <= threshold <= 1.0:
                kind = "0-1 judge score" if judged else "ratio"
                raise ValueError(
                    f"required_gates[{name}] is a {kind} and must be within [0, 1], got {threshold}"
                )
        duplicates = sorted({str(g) for g in self.report_groups if self.report_groups.count(g) > 1})
        if duplicates:
            raise ValueError(f"duplicate report_groups: {duplicates}")
        return self
