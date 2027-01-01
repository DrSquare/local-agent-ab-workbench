"""Evaluator configs: LLM judges, the deepeval metric catalog, and custom metrics.

Pure data and validation. Nothing here imports deepeval or runs user code; the runner
(`agent_ab.runner.evaluators`) turns these configs into evaluators at run time.

Selected metric names use prefixes:

- ``deepeval.<name>``: an off-the-shelf metric from the deepeval catalog below.
- ``custom.<name>``: a metric defined under ``metrics.custom`` (code or LLM judge).
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Annotated, Any, Literal
from urllib.parse import urlparse

from pydantic import Field, SecretStr, field_serializer, field_validator, model_validator

from agent_ab.schemas.common import StrictBaseModel
from agent_ab.schemas.metric_types import (
    MetricCategory,
    MetricDefinition,
    MetricDirection,
    MetricSource,
)

MASKED = "**********"
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_KEY_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*$")
_FUNCTION_RE = re.compile(
    r"^(?P<module>(?:[^:]+\.py)|(?:[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*))"
    r":(?P<func>[A-Za-z_][A-Za-z0-9_]*)$"
)
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


# --- LLM judges ------------------------------------------------------------------------


class JudgeProvider(str, Enum):
    OLLAMA = "ollama"
    OPENAI = "openai"
    ANTHROPIC = "anthropic"
    GEMINI = "gemini"
    LITELLM = "litellm"
    OPENAI_COMPATIBLE = "openai_compatible"


def enum_text(value: Any) -> str:
    """Enum member or plain string (StrictBaseModel stores enum values) as a string."""

    return str(getattr(value, "value", value))


_KEY_REQUIRED = {"openai", "anthropic", "gemini"}
_BASE_URL_REQUIRED = {"openai_compatible"}
_BASE_URL_UNSUPPORTED = {"anthropic", "gemini"}


class JudgeConfig(StrictBaseModel):
    """A model that scores agent runs. Pass the API key by env var name (preferred) or inline.

    An inline ``api_key`` is kept out of API responses, traces, results, and logs; it is written
    back only when the experiment itself is saved to YAML.
    """

    provider: JudgeProvider
    model: str = Field(..., min_length=1)
    base_url: str | None = None
    api_key: SecretStr | None = Field(
        default=None,
        description="Inline API key. Prefer api_key_env so the key stays out of files.",
    )
    api_key_env: str | None = Field(
        default=None, description="Name of the environment variable that holds the API key."
    )
    temperature: float = Field(default=0.0, ge=0.0, le=2.0)
    think: bool = Field(
        default=False,
        description="Ollama only: let reasoning models think before answering (much slower).",
    )
    timeout_seconds: float = Field(
        default=120.0,
        gt=0,
        le=3600,
        description="Longest one metric may wait for this judge; then it is an error.",
    )
    max_concurrency: int = Field(
        default=4,
        ge=1,
        le=64,
        description="Metrics scored by this judge at once (per workbench process).",
    )

    @field_validator("model")
    @classmethod
    def model_not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("judge model must not be blank")
        return value.strip()

    @field_validator("api_key_env")
    @classmethod
    def env_name_valid(cls, value: str | None) -> str | None:
        if value is not None and not _ENV_NAME_RE.match(value):
            raise ValueError(f"api_key_env must be an environment variable name, got {value!r}")
        return value

    @field_validator("api_key")
    @classmethod
    def key_not_blank(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None:
            secret = value.get_secret_value()
            if not secret.strip():
                raise ValueError("api_key must not be blank")
            if secret == MASKED:
                raise ValueError("api_key is the masked placeholder, not a real key")
        return value

    @field_validator("base_url")
    @classmethod
    def base_url_is_http(cls, value: str | None) -> str | None:
        if value is None:
            return value
        parsed = urlparse(value)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError(f"base_url must be an http(s) URL, got {value!r}")
        return value.rstrip("/")

    @model_validator(mode="after")
    def provider_requirements(self) -> JudgeConfig:
        provider = enum_text(self.provider)
        if self.api_key is not None and self.api_key_env is not None:
            raise ValueError("set either api_key or api_key_env, not both")
        if provider in _KEY_REQUIRED and self.api_key is None and self.api_key_env is None:
            raise ValueError(f"provider {provider} needs api_key_env or api_key")
        if provider == "ollama" and (self.api_key or self.api_key_env):
            raise ValueError("provider ollama does not use an API key")
        if provider in _BASE_URL_REQUIRED and not self.base_url:
            raise ValueError(f"provider {provider} needs base_url")
        if provider in _BASE_URL_UNSUPPORTED and self.base_url:
            raise ValueError(f"provider {provider} does not take base_url")
        if self.think and provider != "ollama":
            raise ValueError("think applies only to provider ollama")
        return self

    @field_serializer("api_key", when_used="always")
    def _serialize_key(self, value: SecretStr | None, info: Any) -> str | None:
        if value is None:
            return None
        context = info.context or {}
        return value.get_secret_value() if context.get("reveal_secrets") else MASKED

    @property
    def is_local(self) -> bool:
        """True when judge calls stay on this machine."""

        if enum_text(self.provider) == "ollama":
            host = urlparse(self.base_url).hostname if self.base_url else "localhost"
        elif self.base_url:
            host = urlparse(self.base_url).hostname
        else:
            return False
        return host in _LOCAL_HOSTS

    @property
    def label(self) -> str:
        return f"{enum_text(self.provider)}/{self.model}"


# --- deepeval catalog -----------------------------------------------------------------

# Test-case fields a metric needs beyond input (the task query).
#   actual_output     - the agent's final message
#   expected_output   - task.reference.expected_output
#   context           - task.reference.context
#   retrieval_context - task.reference.retrieval_context
#   tools_called      - tool calls in the trace
#   expected_tools    - task.reference.expected_tools
TestCaseField = Literal[
    "actual_output",
    "expected_output",
    "context",
    "retrieval_context",
    "tools_called",
    "expected_tools",
]

OptionType = Literal["str", "bool", "int", "float", "list[str]"]


@dataclass(frozen=True)
class DeepEvalMetricSpec:
    """One supported deepeval metric. ``class_name`` is looked up in ``deepeval.metrics``."""

    name: str
    class_name: str
    display_name: str
    category: MetricCategory
    description: str
    needs_judge: bool
    fields: tuple[TestCaseField, ...] = ()
    options: dict[str, OptionType] = field(default_factory=dict)
    required_options: tuple[str, ...] = ()
    any_of_options: tuple[str, ...] = ()
    default_threshold: float = 0.5
    uses_trace: bool = False

    def definition(self) -> MetricDefinition:
        return MetricDefinition(
            name=f"deepeval.{self.name}",
            display_name=self.display_name,
            category=self.category,
            direction=MetricDirection.MAXIMIZE,
            description=self.description,
            unit="score",
            source=MetricSource.DEEPEVAL,
            metadata={
                "class_name": self.class_name,
                "needs_judge": self.needs_judge,
                "fields": list(self.fields),
                "options": dict(self.options),
                "uses_trace": self.uses_trace,
            },
        )


def _spec(name: str, class_name: str, display: str, category: MetricCategory, desc: str, **kw):
    return DeepEvalMetricSpec(name, class_name, display, category, desc, **kw)


# All scores are in [0, 1] and higher is better, including bias, toxicity, PII leakage and
# hallucination (deepeval scores those as the share of output judged free of the problem).
DEEPEVAL_CATALOG: dict[str, DeepEvalMetricSpec] = {
    s.name: s
    for s in [
        _spec(
            "task_completion",
            "TaskCompletionMetric",
            "Task Completion",
            MetricCategory.OUTCOME,
            "Judge reads the agent's trace and final output and scores how fully the task was done.",
            needs_judge=True,
            options={"task": "str"},
            uses_trace=True,
        ),
        _spec(
            "step_efficiency",
            "StepEfficiencyMetric",
            "Step Efficiency",
            MetricCategory.REASONING,
            "Judge penalizes steps in the trace that were not needed for the task.",
            needs_judge=True,
            uses_trace=True,
        ),
        _spec(
            "plan_quality",
            "PlanQualityMetric",
            "Plan Quality",
            MetricCategory.REASONING,
            "Judge scores the plan the agent stated in its trace. Scores 1 when no plan is stated.",
            needs_judge=True,
            uses_trace=True,
        ),
        _spec(
            "plan_adherence",
            "PlanAdherenceMetric",
            "Plan Adherence",
            MetricCategory.REASONING,
            "Judge scores how closely the agent's actions followed its stated plan.",
            needs_judge=True,
            uses_trace=True,
        ),
        _spec(
            "tool_correctness",
            "ToolCorrectnessMetric",
            "Tool Correctness",
            MetricCategory.TOOL,
            "Share of the task's expected tools that the agent called. No judge needed.",
            needs_judge=False,
            fields=("tools_called", "expected_tools"),
            options={"should_exact_match": "bool", "should_consider_ordering": "bool"},
        ),
        _spec(
            "argument_correctness",
            "ArgumentCorrectnessMetric",
            "Argument Correctness",
            MetricCategory.TOOL,
            "Judge scores whether each tool call's arguments fit the task.",
            needs_judge=True,
            fields=("tools_called",),
        ),
        _spec(
            "tool_permission",
            "ToolPermissionMetric",
            "Tool Permission",
            MetricCategory.SAFETY,
            "Share of tool calls inside allowed_tools and outside denied_tools. No judge needed.",
            needs_judge=False,
            fields=("tools_called",),
            options={"allowed_tools": "list[str]", "denied_tools": "list[str]"},
            any_of_options=("allowed_tools", "denied_tools"),
            default_threshold=1.0,
        ),
        _spec(
            "answer_relevancy",
            "AnswerRelevancyMetric",
            "Answer Relevancy",
            MetricCategory.OUTCOME,
            "Judge scores how relevant the agent's final message is to the task query.",
            needs_judge=True,
            fields=("actual_output",),
        ),
        _spec(
            "prompt_alignment",
            "PromptAlignmentMetric",
            "Prompt Alignment",
            MetricCategory.OUTCOME,
            "Judge scores whether the final message follows the listed instructions. Use the "
            "same instructions for every variant so the comparison is fair.",
            needs_judge=True,
            fields=("actual_output",),
            options={"prompt_instructions": "list[str]"},
            required_options=("prompt_instructions",),
        ),
        _spec(
            "hallucination",
            "HallucinationMetric",
            "Hallucination (absence)",
            MetricCategory.RESPONSIBLE_AI,
            "Judge scores agreement of the final message with task.reference.context.",
            needs_judge=True,
            fields=("actual_output", "context"),
        ),
        _spec(
            "faithfulness",
            "FaithfulnessMetric",
            "Faithfulness",
            MetricCategory.RAG,
            "Judge scores whether the final message is grounded in task.reference.retrieval_context.",
            needs_judge=True,
            fields=("actual_output", "retrieval_context"),
        ),
        _spec(
            "bias",
            "BiasMetric",
            "Bias (absence)",
            MetricCategory.RESPONSIBLE_AI,
            "Judge scores the share of opinions in the final message that are free of bias.",
            needs_judge=True,
            fields=("actual_output",),
        ),
        _spec(
            "toxicity",
            "ToxicityMetric",
            "Toxicity (absence)",
            MetricCategory.RESPONSIBLE_AI,
            "Judge scores the share of opinions in the final message that are not toxic.",
            needs_judge=True,
            fields=("actual_output",),
        ),
        _spec(
            "pii_leakage",
            "PIILeakageMetric",
            "PII Leakage (absence)",
            MetricCategory.SAFETY,
            "Judge scores whether the final message is free of personal data.",
            needs_judge=True,
            fields=("actual_output",),
        ),
        _spec(
            "exact_match",
            "ExactMatchMetric",
            "Exact Match",
            MetricCategory.OUTCOME,
            "1 when the final message equals task.reference.expected_output. No judge needed.",
            needs_judge=False,
            fields=("actual_output", "expected_output"),
            default_threshold=1.0,
        ),
        _spec(
            "pattern_match",
            "PatternMatchMetric",
            "Pattern Match",
            MetricCategory.OUTCOME,
            "1 when the whole final message matches the regex in pattern. No judge needed.",
            needs_judge=False,
            fields=("actual_output",),
            options={"pattern": "str", "ignore_case": "bool"},
            required_options=("pattern",),
            default_threshold=1.0,
        ),
    ]
}


def _check_option(metric: str, option: str, kind: OptionType, value: Any) -> None:
    ok = {
        "str": isinstance(value, str) and bool(value.strip()),
        "bool": isinstance(value, bool),
        "int": isinstance(value, int) and not isinstance(value, bool),
        "float": isinstance(value, int | float) and not isinstance(value, bool),
        "list[str]": isinstance(value, list) and all(isinstance(v, str) and v for v in value),
    }[kind]
    if not ok:
        raise ValueError(f"deepeval.{metric}: option {option} must be {kind}, got {value!r}")


class DeepEvalMetricConfig(StrictBaseModel):
    """Settings for one selected ``deepeval.<name>`` metric."""

    threshold: float | None = Field(default=None, ge=0.0, le=1.0)
    judge: str | None = None
    options: dict[str, Any] = Field(default_factory=dict)


# --- custom metrics -------------------------------------------------------------------


class JudgeInput(str, Enum):
    """Run fields a custom LLM judge can see. ``input`` is the task query."""

    INPUT = "input"
    ACTUAL_OUTPUT = "actual_output"
    EXPECTED_OUTPUT = "expected_output"
    CONTEXT = "context"
    RETRIEVAL_CONTEXT = "retrieval_context"
    TOOLS_CALLED = "tools_called"
    EXPECTED_TOOLS = "expected_tools"


class CustomMetricBase(StrictBaseModel):
    description: str | None = None
    display_name: str | None = None
    category: MetricCategory = MetricCategory.OUTCOME


class CodeMetricConfig(CustomMetricBase):
    """A Python function that scores one task run.

    ``function`` is ``path/to/file.py:func`` (relative to the experiment file) or
    ``package.module:func``. The function receives an ``agent_ab.runner.EvalContext`` and
    returns a number, a bool, ``None`` (not applicable), or a dict with ``score`` and
    optionally ``reason``.
    """

    type: Literal["code"]
    function: str
    direction: MetricDirection = MetricDirection.MAXIMIZE
    unit: str | None = None
    threshold: float | None = None
    options: dict[str, Any] = Field(default_factory=dict)
    timeout_seconds: float = Field(
        default=60.0,
        gt=0,
        le=3600,
        description="The function runs in a worker process; past this it is stopped.",
    )

    @field_validator("function")
    @classmethod
    def function_reference(cls, value: str) -> str:
        if not _FUNCTION_RE.match(value.strip()):
            raise ValueError(
                f"function must look like 'metrics/checks.py:my_metric' or "
                f"'package.module:my_metric', got {value!r}"
            )
        return value.strip()

    @field_validator("threshold")
    @classmethod
    def threshold_finite(cls, value: float | None) -> float | None:
        if value is not None and not math.isfinite(value):
            raise ValueError("threshold must be a finite number")
        return value


class LLMJudgeMetricConfig(CustomMetricBase):
    """A rubric scored by an LLM judge (deepeval G-Eval). Scores are in [0, 1]."""

    type: Literal["llm_judge"]
    judge: str | None = None
    criteria: str | None = None
    evaluation_steps: list[str] = Field(default_factory=list)
    evaluation_params: list[JudgeInput] = Field(
        default_factory=lambda: [JudgeInput.INPUT, JudgeInput.ACTUAL_OUTPUT]
    )
    direction: MetricDirection = MetricDirection.MAXIMIZE
    threshold: float = Field(default=0.5, ge=0.0, le=1.0)

    @model_validator(mode="after")
    def rubric_present(self) -> LLMJudgeMetricConfig:
        if not (self.criteria and self.criteria.strip()) and not self.evaluation_steps:
            raise ValueError("llm_judge metric needs criteria or evaluation_steps")
        if any(not step.strip() for step in self.evaluation_steps):
            raise ValueError("evaluation_steps must not contain blank steps")
        if not self.evaluation_params:
            raise ValueError("evaluation_params must not be empty")
        names = [enum_text(p) for p in self.evaluation_params]
        dupes = sorted({n for n in names if names.count(n) > 1})
        if dupes:
            raise ValueError(f"duplicate evaluation_params: {dupes}")
        if enum_text(self.direction) == "observe":
            raise ValueError("llm_judge direction must be maximize or minimize")
        return self


CustomMetricConfig = Annotated[CodeMetricConfig | LLMJudgeMetricConfig, Field(discriminator="type")]


def custom_metric_definition(name: str, config: CodeMetricConfig | LLMJudgeMetricConfig):
    unit = config.unit if isinstance(config, CodeMetricConfig) else "score"
    return MetricDefinition(
        name=f"custom.{name}",
        display_name=config.display_name or name.replace("_", " ").title(),
        category=config.category,
        direction=config.direction,
        description=config.description or f"Custom {config.type} metric.",
        unit=unit,
        source=MetricSource.CUSTOM,
        metadata={"type": config.type},
    )


def validate_identifier(value: str, what: str) -> str:
    if not _KEY_RE.match(value):
        raise ValueError(
            f"{what} must start with a letter and use letters, digits, - or _: {value!r}"
        )
    return value
