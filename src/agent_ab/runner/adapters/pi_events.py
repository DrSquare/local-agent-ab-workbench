"""Turn the pi coding agent's ``--mode json`` event stream into trace spans.

Each stdout line is one JSON event (see pi's docs/json.md). Events carry no timestamps of
their own, so the caller passes the time each line arrived. The resulting tree is::

    agent_session
    |-- turn 1                 (turn_start .. turn_end)
    |   |-- llm_call           (assistant message_start .. message_end)
    |   `-- tool_call: bash    (tool_execution_start .. tool_execution_end)
    `-- turn 2 ...
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from agent_ab.telemetry.recorder import SpanHandle, TraceRecorder
from agent_ab.telemetry.schemas import LLMCallDetail, MessagePreview, SpanKind, ToolCallDetail


def _text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    parts: list[str] = []
    for block in content or []:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text":
            parts.append(block.get("text", ""))
        elif block.get("type") == "toolCall":
            args = json.dumps(block.get("arguments", {}), ensure_ascii=False)
            parts.append(f"[tool call] {block.get('name')} {args}")
    return "\n".join(p for p in parts if p)


def _thinking_of(content: Any) -> str:
    if not isinstance(content, list):
        return ""
    return "\n".join(
        b.get("thinking", "")
        for b in content
        if isinstance(b, dict) and b.get("type") == "thinking"
    )


@dataclass
class PiEventIngestor:
    """Feed lines with :meth:`feed`; spans are opened and closed on the recorder as they arrive."""

    recorder: TraceRecorder
    session: SpanHandle
    final_output: str | None = None
    model: str | None = None
    provider: str | None = None
    turns: int = 0
    non_json_lines: list[str] = field(default_factory=list)
    _turn: SpanHandle | None = None
    _llm: SpanHandle | None = None
    _tools: dict[str, SpanHandle] = field(default_factory=dict)
    _pending_inputs: list[MessagePreview] = field(default_factory=list)

    def feed(self, line: str, at: datetime) -> None:
        line = line.strip()
        if not line:
            return
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            self.non_json_lines.append(line)
            return
        if not isinstance(event, dict):
            return
        handler = getattr(self, f"_on_{event.get('type')}", None)
        if handler is not None:
            handler(event, at)

    def close(self, at: datetime) -> None:
        """End any span the agent left open (crash, timeout, or kill)."""

        for handle in [*self._tools.values(), self._llm, self._turn]:
            if handle is not None and handle.end_time is None:
                handle.fail("agent stopped before this step finished")
                self.recorder.end_span(handle, end_time=at)
        self._tools.clear()
        self._llm = self._turn = None

    # --- event handlers -------------------------------------------------------------

    def _on_session(self, event: dict, at: datetime) -> None:
        self.session.attributes["pi_session_version"] = event.get("version")

    def _on_turn_start(self, event: dict, at: datetime) -> None:
        self.turns += 1
        self._turn = self.recorder.start_span(
            f"turn {self.turns}", SpanKind.OTHER, parent=self.session, start_time=at
        )

    def _on_turn_end(self, event: dict, at: datetime) -> None:
        if self._turn is not None:
            self.recorder.end_span(self._turn, end_time=at)
            self._turn = None

    def _on_message_start(self, event: dict, at: datetime) -> None:
        message = event.get("message") or {}
        role = message.get("role")
        if role == "assistant":
            parent = self._turn or self.session
            self._llm = self.recorder.start_span(
                "llm_call", SpanKind.LLM_CALL, parent=parent, start_time=at
            )

    def _on_message_end(self, event: dict, at: datetime) -> None:
        message = event.get("message") or {}
        role = message.get("role")
        policy = self.recorder.policy
        if role in {"user", "toolResult"}:
            if policy.capture_model_messages:
                self._pending_inputs.append(
                    MessagePreview(
                        role="user" if role == "user" else "tool",
                        content=policy.preview(_text_of(message.get("content"))) or "",
                    )
                )
            return
        if role != "assistant" or self._llm is None:
            return
        usage = message.get("usage") or {}
        text = _text_of(message.get("content"))
        self.model = message.get("model") or self.model
        self.provider = message.get("provider") or self.provider
        self._llm.name = f"llm_call: {self.model or 'model'}"
        self._llm.detail = LLMCallDetail(
            provider=self.provider,
            model=self.model,
            input_messages=self._pending_inputs,
            output_preview=policy.preview(text) if policy.capture_outputs else None,
            input_tokens=usage.get("input"),
            output_tokens=usage.get("output"),
            stop_reason=message.get("stopReason"),
        )
        thinking = _thinking_of(message.get("content"))
        if thinking and policy.capture_outputs:
            self._llm.attributes["thinking_preview"] = policy.preview(thinking)
        if usage.get("cacheRead"):
            self._llm.attributes["cache_read_tokens"] = usage["cacheRead"]
        if message.get("errorMessage"):
            self._llm.fail(str(message["errorMessage"]))
        self.recorder.end_span(self._llm, end_time=at)
        self._llm = None
        self._pending_inputs = []
        plain = _text_of([b for b in message.get("content") or [] if b.get("type") == "text"])
        if plain:
            self.final_output = plain

    def _on_tool_execution_start(self, event: dict, at: datetime) -> None:
        call_id = str(event.get("toolCallId"))
        name = event.get("toolName") or "tool"
        handle = self.recorder.start_span(
            f"tool_call: {name}",
            SpanKind.TOOL_CALL,
            parent=self._turn or self.session,
            start_time=at,
        )
        args = event.get("args")
        handle.detail = ToolCallDetail(
            tool_name=name,
            tool_call_id=call_id,
            arguments=args if isinstance(args, dict) else {"value": args},
        )
        self._tools[call_id] = handle

    def _on_tool_execution_end(self, event: dict, at: datetime) -> None:
        handle = self._tools.pop(str(event.get("toolCallId")), None)
        if handle is None:
            return
        result = event.get("result") or {}
        text = _text_of(result.get("content")) if isinstance(result, dict) else str(result)
        is_error = bool(event.get("isError"))
        assert isinstance(handle.detail, ToolCallDetail)
        handle.detail = handle.detail.model_copy(
            update={
                "result_preview": self.recorder.policy.preview(text),
                "is_error": is_error,
            }
        )
        if is_error:
            handle.fail(self.recorder.policy.preview(text) or "tool error")
        self.recorder.end_span(handle, end_time=at)
