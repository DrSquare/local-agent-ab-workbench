"""Metric enums and the metric definition model, shared by the registry and evaluators."""

from __future__ import annotations

from enum import Enum
from typing import Any

from pydantic import Field

from agent_ab.schemas.common import StrictBaseModel


class MetricCategory(str, Enum):
    OUTCOME = "outcome"
    REASONING = "reasoning"
    TOOL = "tool"
    WORKFLOW = "workflow"
    PERFORMANCE = "performance"
    COST = "cost"
    SAFETY = "safety"
    RAG = "rag"
    MEMORY = "memory"
    STOCHASTIC = "stochastic"
    TRACE = "trace"
    DAG = "dag"
    RESPONSIBLE_AI = "responsible_ai"


class MetricDirection(str, Enum):
    MAXIMIZE = "maximize"
    MINIMIZE = "minimize"
    OBSERVE = "observe"


class MetricSource(str, Enum):
    AGENTEVAL_DOTNET = "agenteval_dotnet"
    AGENTEVAL_DAG_PAPER = "agenteval_dag_paper"
    DESKTOP_AGENT_AB = "desktop_agent_ab"
    COMMON_AGENT_EVAL = "common_agent_eval"
    DEEPEVAL = "deepeval"
    CUSTOM = "custom"


class MetricDefinition(StrictBaseModel):
    name: str
    display_name: str
    category: MetricCategory
    direction: MetricDirection
    description: str
    unit: str | None = None
    source: MetricSource = MetricSource.COMMON_AGENT_EVAL
    enabled_by_default: bool = False
    metadata: dict[str, Any] = Field(default_factory=dict)
