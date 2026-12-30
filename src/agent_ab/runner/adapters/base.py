"""Adapter contract: how the runner hands one task to an agent and gets spans back."""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from agent_ab.runner.clock import RunClock
from agent_ab.schemas.common import ModelConfig, ToolPolicyOverride
from agent_ab.schemas.experiment import AgentVariant, RunLimits
from agent_ab.schemas.harness import HarnessProfile, ResolvedTools
from agent_ab.schemas.prompt_object import PromptMessage, PromptObject
from agent_ab.schemas.task import TaskCase
from agent_ab.telemetry.recorder import SpanHandle, TraceRecorder
from agent_ab.telemetry.schemas import SpanKind

# A step is one model call or one tool call, as in the step_count metric.
STEP_KINDS = frozenset({SpanKind.LLM_CALL, SpanKind.TOOL_CALL})


def count_steps(recorder: TraceRecorder) -> int:
    return sum(1 for h in recorder.handles if h.kind in STEP_KINDS)


def step_limit_error(limit: int) -> str:
    return f"stopped: more than {limit} steps (limits.max_steps_per_task)"


@dataclass
class AdapterContext:
    """Everything an adapter needs for one task run. Adapters must not touch anything else."""

    variant_id: str
    variant: AgentVariant
    prompt: PromptObject
    messages: list[PromptMessage]
    model: ModelConfig
    task: TaskCase
    workspace: Path
    scratch_dir: Path
    limits: RunLimits
    seed: int | None
    repetition: int
    base_dir: Path
    recorder: TraceRecorder
    session_span: SpanHandle
    clock: RunClock
    tool_policy: ToolPolicyOverride | None = None
    cancel: threading.Event = field(default_factory=threading.Event)
    run_id: str = "run"
    harness: HarnessProfile | None = None
    tools: ResolvedTools | None = None
    sandbox: Any = None
    offline: bool = True


@dataclass
class AdapterOutcome:
    exit_code: int | None = 0
    timed_out: bool = False
    cancelled: bool = False
    final_output: str | None = None
    error: str | None = None
    argv: list[str] = field(default_factory=list)
    stderr: str | None = None
    step_limited: bool = False


class Adapter(Protocol):
    name: str

    def run(self, ctx: AdapterContext) -> AdapterOutcome:
        """Run the agent in ``ctx.workspace`` and record its steps under ``ctx.session_span``."""
        ...


class AdapterNotAvailable(RuntimeError):
    """Raised for adapter kinds the runner cannot execute yet."""
