"""Module 3: typed trace and span contracts.

A Trace is one task run (variant x task x repetition). Its spans form a tree rooted at a
single ``task_run`` span. IDs follow OpenTelemetry conventions (32-hex trace IDs, 16-hex
span IDs) so traces can be exported to OTel tooling later without re-keying.
"""

from __future__ import annotations

import re
from datetime import datetime
from enum import Enum
from typing import Annotated, Any, Literal

from pydantic import Field, field_validator, model_validator

from agent_ab.schemas.common import StrictBaseModel

TRACE_SCHEMA_VERSION = 1

_TRACE_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_SPAN_ID_RE = re.compile(r"^[0-9a-f]{16}$")
_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


class SpanKind(str, Enum):
    TASK_RUN = "task_run"
    SETUP_WORKSPACE = "setup_workspace"
    AGENT_SESSION = "agent_session"
    LLM_CALL = "llm_call"
    TOOL_CALL = "tool_call"
    SHELL_ACTION = "shell_action"
    DESKTOP_ACTION = "desktop_action"
    VALIDATOR = "validator"
    SCORING = "scoring"
    EVALUATOR = "evaluator"
    OTHER = "other"


class SpanStatus(str, Enum):
    OK = "ok"
    ERROR = "error"
    UNSET = "unset"


class ValidatorOutcome(str, Enum):
    PASS = "pass"
    FAIL = "fail"
    SKIPPED = "skipped"


# --- typed span details ---------------------------------------------------------------


class MessagePreview(StrictBaseModel):
    role: str
    content: str


class WorkspaceDetail(StrictBaseModel):
    type: Literal["setup_workspace"] = "setup_workspace"
    fixture: str
    workspace_path: str
    files: list[str] = Field(default_factory=list)


class AgentSessionDetail(StrictBaseModel):
    type: Literal["agent_session"] = "agent_session"
    adapter: str
    model: str | None = None
    provider: str | None = None
    argv: list[str] = Field(default_factory=list)
    exit_code: int | None = None
    timed_out: bool = False
    output_preview: str | None = None
    stderr_preview: str | None = None


class LLMCallDetail(StrictBaseModel):
    type: Literal["llm_call"] = "llm_call"
    provider: str | None = None
    model: str | None = None
    input_messages: list[MessagePreview] = Field(default_factory=list)
    output_preview: str | None = None
    parameters: dict[str, Any] = Field(default_factory=dict)
    input_tokens: int | None = Field(default=None, ge=0)
    output_tokens: int | None = Field(default=None, ge=0)
    stop_reason: str | None = None


class ToolCallDetail(StrictBaseModel):
    type: Literal["tool_call"] = "tool_call"
    tool_name: str = Field(..., min_length=1, description="The name the agent reported.")
    canonical_name: str | None = Field(
        default=None,
        description="The workbench name (shell, read_file, ...) so tool use compares across "
        "agents; set by the runner from the harness profile.",
    )
    tool_call_id: str | None = None
    arguments: dict[str, Any] = Field(default_factory=dict)
    result_preview: str | None = None
    is_error: bool = False
    policy: str | None = None


class ShellActionDetail(StrictBaseModel):
    type: Literal["shell_action"] = "shell_action"
    command: str = Field(..., min_length=1)
    cwd: str | None = None
    exit_code: int | None = None
    stdout_preview: str | None = None
    stderr_preview: str | None = None


class DesktopActionDetail(StrictBaseModel):
    type: Literal["desktop_action"] = "desktop_action"
    action: str = Field(..., min_length=1)
    target: str | None = None
    screenshot_before: str | None = None
    screenshot_after: str | None = None


class ValidatorDetail(StrictBaseModel):
    type: Literal["validator"] = "validator"
    validator_type: str
    path: str | None = None
    expected: str | None = None
    observed: str | None = None
    outcome: ValidatorOutcome


class ScoringDetail(StrictBaseModel):
    type: Literal["scoring"] = "scoring"
    task_success: bool
    metrics: dict[str, float | int | bool | None] = Field(default_factory=dict)


class EvaluatorDetail(StrictBaseModel):
    """One metric evaluation of a task run: deepeval, custom code, or custom LLM judge."""

    type: Literal["evaluator"] = "evaluator"
    metric: str
    engine: Literal["deepeval", "code", "llm_judge"]
    score: float | None = None
    passed: bool | None = None
    threshold: float | None = None
    reason: str | None = None
    judge: str | None = Field(default=None, description="provider/model; never the API key")
    skipped: str | None = Field(default=None, description="why the metric did not apply")
    error: str | None = None
    cached: bool = Field(default=False, description="score reused from the judge cache")


SpanDetail = Annotated[
    WorkspaceDetail
    | AgentSessionDetail
    | LLMCallDetail
    | ToolCallDetail
    | ShellActionDetail
    | DesktopActionDetail
    | ValidatorDetail
    | ScoringDetail
    | EvaluatorDetail,
    Field(discriminator="type"),
]


# --- spans and traces -------------------------------------------------------------------


class SpanEvent(StrictBaseModel):
    name: str = Field(..., min_length=1)
    timestamp: datetime
    attributes: dict[str, Any] = Field(default_factory=dict)


class Span(StrictBaseModel):
    span_id: str
    parent_span_id: str | None = None
    name: str = Field(..., min_length=1)
    kind: SpanKind
    start_time: datetime
    end_time: datetime
    status: SpanStatus = SpanStatus.UNSET
    status_message: str | None = None
    attributes: dict[str, Any] = Field(default_factory=dict)
    events: list[SpanEvent] = Field(default_factory=list)
    detail: SpanDetail | None = None

    @field_validator("span_id", "parent_span_id")
    @classmethod
    def span_ids_are_hex(cls, value: str | None) -> str | None:
        if value is not None and not _SPAN_ID_RE.match(value):
            raise ValueError(f"span id must be 16 lowercase hex characters: {value!r}")
        return value

    @model_validator(mode="after")
    def span_is_consistent(self) -> Span:
        if self.end_time < self.start_time:
            raise ValueError(f"span {self.span_id} ends before it starts")
        if self.parent_span_id == self.span_id:
            raise ValueError(f"span {self.span_id} cannot be its own parent")
        if self.detail is not None and self.detail.type != self.kind:
            raise ValueError(
                f"span {self.span_id} of kind '{self.kind}' cannot carry "
                f"'{self.detail.type}' detail"
            )
        return self

    @property
    def duration_ms(self) -> float:
        return (self.end_time - self.start_time).total_seconds() * 1000


class Trace(StrictBaseModel):
    schema_version: int = TRACE_SCHEMA_VERSION
    trace_id: str
    run_id: str
    experiment: str = Field(..., min_length=1)
    variant: str = Field(..., min_length=1)
    variant_label: str | None = None
    task_id: str = Field(..., min_length=1)
    repetition: int = Field(default=1, ge=1)
    spans: list[Span] = Field(min_length=1)
    attributes: dict[str, Any] = Field(default_factory=dict)

    @field_validator("schema_version")
    @classmethod
    def supported_schema_version(cls, value: int) -> int:
        if value != TRACE_SCHEMA_VERSION:
            raise ValueError(f"unsupported trace schema_version {value}")
        return value

    @field_validator("trace_id")
    @classmethod
    def trace_id_is_hex(cls, value: str) -> str:
        if not _TRACE_ID_RE.match(value):
            raise ValueError(f"trace id must be 32 lowercase hex characters: {value!r}")
        return value

    @field_validator("run_id")
    @classmethod
    def run_id_is_safe(cls, value: str) -> str:
        if not _RUN_ID_RE.match(value):
            raise ValueError(f"run id may contain only letters, digits, '.', '_', '-': {value!r}")
        return value

    @model_validator(mode="after")
    def spans_form_one_tree(self) -> Trace:
        ids = [span.span_id for span in self.spans]
        duplicates = sorted({span_id for span_id in ids if ids.count(span_id) > 1})
        if duplicates:
            raise ValueError(f"duplicate span ids: {duplicates}")

        roots = [span for span in self.spans if span.parent_span_id is None]
        if len(roots) != 1:
            raise ValueError(f"trace must have exactly one root span, found {len(roots)}")
        if roots[0].kind != SpanKind.TASK_RUN:
            raise ValueError("root span must have kind 'task_run'")

        known = set(ids)
        orphans = sorted(
            span.span_id for span in self.spans if span.parent_span_id not in (None, *known)
        )
        if orphans:
            raise ValueError(f"spans reference unknown parents: {orphans}")

        children = self.children_by_parent()
        reachable: set[str] = set()
        stack = [roots[0].span_id]
        while stack:
            current = stack.pop()
            reachable.add(current)
            stack.extend(child.span_id for child in children.get(current, []))
        unreachable = sorted(known - reachable)
        if unreachable:
            raise ValueError(
                f"spans form a cycle and are not reachable from the root: {unreachable}"
            )
        return self

    # --- helpers ------------------------------------------------------------------

    @property
    def root(self) -> Span:
        return next(span for span in self.spans if span.parent_span_id is None)

    @property
    def duration_ms(self) -> float:
        return self.root.duration_ms

    def children_by_parent(self) -> dict[str | None, list[Span]]:
        children: dict[str | None, list[Span]] = {}
        for span in sorted(self.spans, key=lambda s: s.start_time):
            children.setdefault(span.parent_span_id, []).append(span)
        return children

    def spans_of_kind(self, kind: SpanKind | str) -> list[Span]:
        value = kind.value if isinstance(kind, SpanKind) else kind
        return [span for span in self.spans if span.kind == value]
