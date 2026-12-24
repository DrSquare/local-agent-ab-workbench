"""Build traces while a task run executes, and keep captured text safe to store."""

from __future__ import annotations

import re
import secrets
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from agent_ab.telemetry.schemas import Span, SpanDetail, SpanEvent, SpanKind, SpanStatus, Trace

# Secrets that commonly leak into agent transcripts. Matches are replaced, never stored.
_SECRET_PATTERNS = [
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"),  # OpenAI/Anthropic style keys
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"),  # GitHub tokens
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),  # AWS access key IDs
    re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),  # Slack tokens
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{12,}"),
    re.compile(
        r"(?i)\b(api[_-]?key|token|secret|password|passwd)(\s*[:=]\s*)(['\"]?)[^\s'\"]{6,}\3"
    ),
]
REDACTED = "[REDACTED]"


def new_trace_id() -> str:
    return secrets.token_hex(16)


def new_span_id() -> str:
    return secrets.token_hex(8)


def utcnow() -> datetime:
    return datetime.now(UTC)


def redact(text: str) -> str:
    """Replace likely credentials in ``text`` with ``[REDACTED]``."""

    for pattern in _SECRET_PATTERNS:
        if pattern.groups >= 2:
            text = pattern.sub(lambda m: f"{m.group(1)}{m.group(2)}{REDACTED}", text)
        else:
            text = pattern.sub(REDACTED, text)
    return text


@dataclass(frozen=True)
class CapturePolicy:
    """What a recorder may keep, derived from an experiment's TracingConfig."""

    max_preview_chars: int = 2000
    redact_secrets: bool = True
    capture_inputs: bool = True
    capture_outputs: bool = True
    capture_model_messages: bool = True

    def preview(self, text: str | None) -> str | None:
        """Return ``text`` redacted and cut to ``max_preview_chars``."""

        if text is None:
            return None
        if self.redact_secrets:
            text = redact(text)
        limit = self.max_preview_chars
        if limit == 0:
            return ""
        if len(text) > limit:
            return text[:limit] + f"... [{len(text) - limit} more chars]"
        return text


@dataclass
class SpanHandle:
    """A span under construction; fields can be updated until it ends."""

    span_id: str
    parent_span_id: str | None
    name: str
    kind: SpanKind
    start_time: datetime
    attributes: dict[str, Any] = field(default_factory=dict)
    events: list[SpanEvent] = field(default_factory=list)
    detail: SpanDetail | None = None
    status: SpanStatus = SpanStatus.UNSET
    status_message: str | None = None
    end_time: datetime | None = None
    clock: Callable[[], datetime] = utcnow

    def event(self, name: str, **attributes: Any) -> None:
        self.events.append(SpanEvent(name=name, timestamp=self.clock(), attributes=attributes))

    def fail(self, message: str) -> None:
        self.status = SpanStatus.ERROR
        self.status_message = message

    def to_span(self) -> Span:
        return Span(
            span_id=self.span_id,
            parent_span_id=self.parent_span_id,
            name=self.name,
            kind=self.kind,
            start_time=self.start_time,
            end_time=self.end_time or self.clock(),
            status=self.status,
            status_message=self.status_message,
            attributes=self.attributes,
            events=self.events,
            detail=self.detail,
        )


class TraceRecorder:
    """Collects spans for one task run and builds a validated :class:`Trace`."""

    def __init__(
        self,
        *,
        run_id: str,
        experiment: str,
        variant: str,
        task_id: str,
        repetition: int = 1,
        variant_label: str | None = None,
        policy: CapturePolicy | None = None,
        trace_id: str | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.clock = clock or utcnow
        self.trace_id = trace_id or new_trace_id()
        self.run_id = run_id
        self.experiment = experiment
        self.variant = variant
        self.variant_label = variant_label
        self.task_id = task_id
        self.repetition = repetition
        self.policy = policy or CapturePolicy()
        self.attributes: dict[str, Any] = {}
        self._spans: list[SpanHandle] = []
        self._stack: list[SpanHandle] = []

    @property
    def handles(self) -> list[SpanHandle]:
        """Spans recorded so far, in start order (open ones included)."""

        return list(self._spans)

    @property
    def current(self) -> SpanHandle | None:
        return self._stack[-1] if self._stack else None

    def start_span(
        self,
        name: str,
        kind: SpanKind,
        *,
        parent: SpanHandle | None = None,
        start_time: datetime | None = None,
        detail: SpanDetail | None = None,
        **attributes: Any,
    ) -> SpanHandle:
        parent = parent if parent is not None else self.current
        handle = SpanHandle(
            span_id=new_span_id(),
            parent_span_id=parent.span_id if parent else None,
            name=name,
            kind=kind,
            start_time=start_time or self.clock(),
            attributes=dict(attributes),
            detail=detail,
            clock=self.clock,
        )
        self._spans.append(handle)
        return handle

    def end_span(self, handle: SpanHandle, *, end_time: datetime | None = None) -> None:
        handle.end_time = end_time or self.clock()
        if handle.status == SpanStatus.UNSET:
            handle.status = SpanStatus.OK

    @contextmanager
    def span(
        self, name: str, kind: SpanKind, *, detail: SpanDetail | None = None, **attributes: Any
    ) -> Iterator[SpanHandle]:
        """Open a child of the current span; exceptions mark it as an error and propagate."""

        handle = self.start_span(name, kind, detail=detail, **attributes)
        self._stack.append(handle)
        try:
            yield handle
        except BaseException as exc:
            handle.fail(f"{type(exc).__name__}: {exc}")
            raise
        finally:
            self._stack.pop()
            self.end_span(handle)

    def build(self) -> Trace:
        for handle in self._spans:
            if handle.end_time is None:
                self.end_span(handle)
        return Trace(
            trace_id=self.trace_id,
            run_id=self.run_id,
            experiment=self.experiment,
            variant=self.variant,
            variant_label=self.variant_label,
            task_id=self.task_id,
            repetition=self.repetition,
            spans=[handle.to_span() for handle in self._spans],
            attributes=self.attributes,
        )
