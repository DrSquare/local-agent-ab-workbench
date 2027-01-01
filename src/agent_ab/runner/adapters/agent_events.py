"""Turn Hermes and OpenClaw output into trace spans, and pick the reader for a harness.

Hermes ``--format stream-json`` writes one JSON object per line (documented at
https://hermesagent.com/docs/reference/cli-commands)::

    {"type": "system", "subtype": "init", "model": ..., "session_id": ...}
    {"type": "text", "text": "<delta>"}
    {"type": "tool_use", "name": ..., "input": {...}, "tool_call_id": ...}
    {"type": "tool_result", "name": ..., "output": ..., "duration_ms": ..., "is_error": ...}
    {"type": "result", "exit_code": ..., "text": ..., "tokens": {"input": ..., "output": ...}}

Model text between tool calls becomes an ``llm_call`` span; each tool_use/tool_result pair
becomes a ``tool_call`` span. Token counts arrive once, for the whole run, and are recorded
on the last model span.

OpenClaw ``agent exec --json`` prints one JSON object at the end (documented at
https://docs.openclaw.ai/cli/agent) with ``final``, ``usage``, ``toolSummary``, ``model``.
It has no per-step events, so the trace gets one summary ``llm_call`` span for the run.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from agent_ab.runner.adapters.pi_events import PiEventIngestor
from agent_ab.telemetry.recorder import SpanHandle, TraceRecorder
from agent_ab.telemetry.schemas import LLMCallDetail, SpanKind, ToolCallDetail


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and value >= 0 else None


def _first(mapping: dict, *keys: str) -> Any:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return None


@dataclass
class HermesStreamIngestor:
    recorder: TraceRecorder
    session: SpanHandle
    final_output: str | None = None
    model: str | None = None
    error: str | None = None
    non_json_lines: list[str] = field(default_factory=list)
    _llm: SpanHandle | None = None
    _llm_text: list[str] = field(default_factory=list)
    _last_llm: SpanHandle | None = None
    _tools: dict[str, SpanHandle] = field(default_factory=dict)
    _calls: int = 0

    def feed(self, line: str, at: datetime) -> None:
        line = line.strip()
        if not line:
            return
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            self.non_json_lines.append(line)
            return
        if isinstance(event, dict):
            handler = getattr(self, f"_on_{event.get('type')}", None)
            if handler is not None:
                handler(event, at)

    def close(self, at: datetime) -> None:
        self._end_llm(at)
        for handle in self._tools.values():
            handle.fail("agent stopped before this tool finished")
            self.recorder.end_span(handle, end_time=at)
        self._tools.clear()

    def _start_llm(self, at: datetime) -> None:
        if self._llm is None:
            self._llm = self.recorder.start_span(
                f"llm_call: {self.model or 'model'}",
                SpanKind.LLM_CALL,
                parent=self.session,
                start_time=at,
            )
            self._llm_text = []

    def _end_llm(self, at: datetime) -> None:
        if self._llm is None:
            return
        policy = self.recorder.policy
        text = "".join(self._llm_text)
        self._llm.detail = LLMCallDetail(
            model=self.model,
            output_preview=policy.preview(text) if policy.capture_outputs else None,
        )
        self.recorder.end_span(self._llm, end_time=at)
        self._last_llm, self._llm = self._llm, None

    def _on_system(self, event: dict, at: datetime) -> None:
        self.model = event.get("model") or self.model
        if event.get("session_id"):
            self.session.attributes["hermes_session_id"] = event["session_id"]

    def _on_text(self, event: dict, at: datetime) -> None:
        self._start_llm(at)
        self._llm_text.append(str(event.get("text") or ""))

    def _on_tool_use(self, event: dict, at: datetime) -> None:
        self._end_llm(at)
        self._calls += 1
        call_id = str(event.get("tool_call_id") or f"call-{self._calls}")
        name = str(event.get("name") or "tool")
        args = event.get("input")
        handle = self.recorder.start_span(
            f"tool_call: {name}", SpanKind.TOOL_CALL, parent=self.session, start_time=at
        )
        handle.detail = ToolCallDetail(
            tool_name=name,
            tool_call_id=call_id,
            arguments=args if isinstance(args, dict) else {"value": args},
        )
        self._tools[call_id] = handle

    def _on_tool_result(self, event: dict, at: datetime) -> None:
        call_id = str(event.get("tool_call_id") or "")
        handle = self._tools.pop(call_id, None)
        if handle is None and self._tools:  # no id: close the oldest open call
            handle = self._tools.pop(next(iter(self._tools)))
        if handle is None:
            return
        output = event.get("output")
        text = output if isinstance(output, str) else json.dumps(output, ensure_ascii=False)
        is_error = bool(event.get("is_error"))
        assert isinstance(handle.detail, ToolCallDetail)
        handle.detail = handle.detail.model_copy(
            update={"result_preview": self.recorder.policy.preview(text), "is_error": is_error}
        )
        if is_error:
            handle.fail(self.recorder.policy.preview(text) or "tool error")
        if isinstance(event.get("duration_ms"), int | float):
            handle.attributes["reported_duration_ms"] = event["duration_ms"]
        self.recorder.end_span(handle, end_time=at)

    def _on_result(self, event: dict, at: datetime) -> None:
        self._end_llm(at)
        text = event.get("text")
        if isinstance(text, str) and text.strip():
            self.final_output = text
        elif self._last_llm is not None:
            detail = self._last_llm.detail
            self.final_output = getattr(detail, "output_preview", None)
        if event.get("error"):
            self.error = str(event["error"])
        tokens = event.get("tokens") or {}
        if isinstance(tokens, dict) and self._last_llm is not None:
            detail = self._last_llm.detail
            if isinstance(detail, LLMCallDetail):
                self._last_llm.detail = detail.model_copy(
                    update={
                        "input_tokens": _int(tokens.get("input")),
                        "output_tokens": _int(tokens.get("output")),
                    }
                )
                self._last_llm.attributes["tokens_are_run_total"] = True


@dataclass
class OpenClawJsonIngestor:
    recorder: TraceRecorder
    session: SpanHandle
    final_output: str | None = None
    model: str | None = None
    error: str | None = None
    non_json_lines: list[str] = field(default_factory=list)
    _lines: list[str] = field(default_factory=list)
    _started: datetime | None = None

    def feed(self, line: str, at: datetime) -> None:
        if self._started is None:
            self._started = at
        self._lines.append(line)

    def _payload(self) -> dict | None:
        text = "".join(self._lines).strip()
        candidates = [text, *reversed([ln.strip() for ln in self._lines if ln.strip()])]
        for candidate in candidates:
            try:
                data = json.loads(candidate)
            except json.JSONDecodeError:
                continue
            if isinstance(data, dict):
                return data
        return None

    def close(self, at: datetime) -> None:
        data = self._payload()
        if data is None:
            if self._lines:
                self.error = "openclaw printed no JSON result"
            return
        if data.get("ok") is False or data.get("status") in {"error", "timeout"}:
            err = data.get("error")
            self.error = (
                err.get("message") if isinstance(err, dict) else str(err or data.get("status"))
            )
        final = data.get("final")
        if not final:
            payloads = data.get("payloads") or []
            final = "\n".join(
                p.get("text", "") for p in payloads if isinstance(p, dict) and p.get("text")
            )
        self.final_output = final or None
        self.model = data.get("model") or self.model
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        span = self.recorder.start_span(
            f"llm_call: {self.model or 'model'} (whole run)",
            SpanKind.LLM_CALL,
            parent=self.session,
            start_time=self._started or at,
        )
        span.detail = LLMCallDetail(
            provider=data.get("provider"),
            model=self.model,
            output_preview=self.recorder.policy.preview(self.final_output),
            input_tokens=_int(
                _first(
                    usage, "input", "inputTokens", "input_tokens", "promptTokens", "prompt_tokens"
                )
            ),
            output_tokens=_int(
                _first(
                    usage,
                    "output",
                    "outputTokens",
                    "output_tokens",
                    "completionTokens",
                    "completion_tokens",
                )
            ),
        )
        span.attributes["aggregate"] = "OpenClaw reports one summary per run, not per call"
        if isinstance(data.get("toolSummary"), dict):
            self.session.attributes["openclaw_tool_summary"] = data["toolSummary"]
        if data.get("costUsd") is not None:
            self.session.attributes["reported_cost_usd"] = data["costUsd"]
        self.recorder.end_span(span, end_time=at)


INGESTORS = {
    "pi_json": PiEventIngestor,
    "hermes_stream_json": HermesStreamIngestor,
    "openclaw_json": OpenClawJsonIngestor,
}


def make_ingestor(output: str | None, recorder: TraceRecorder, session: SpanHandle):
    """The reader for an output format, or None for plain text."""

    if not output or output == "text":
        return None
    try:
        return INGESTORS[output](recorder=recorder, session=session)
    except KeyError:
        raise ValueError(
            f"unknown agent output format '{output}'; known: text, {', '.join(INGESTORS)}"
        ) from None
