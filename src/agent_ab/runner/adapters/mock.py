"""Deterministic mock agent for offline runs, tests, and UI demos.

The mock "solves" a task by applying the operations in ``task.metadata.mock_solution``.
Whether it succeeds is drawn from a seeded RNG, with the probability given by
``variant.metadata.mock_success_rate`` (default 1.0). The seed mixes the experiment seed,
variant, task, repetition, and a fingerprint of the prompt and model, so editing a prompt in
the Playground changes the outcome, but rerunning the same config always gives the same result.

Supported operations::

    {op: rename, path: a.txt, to: b.txt}
    {op: write, path: a.txt, content: "..."}
    {op: append, path: a.txt, content: "..."}
    {op: delete, path: a.txt}
"""

from __future__ import annotations

import hashlib
import json
import random
from pathlib import Path
from typing import Any

from agent_ab.runner.adapters.base import (
    AdapterContext,
    AdapterOutcome,
    step_limit_error,
)
from agent_ab.telemetry.schemas import (
    LLMCallDetail,
    MessagePreview,
    SpanKind,
    ToolCallDetail,
)


def _fingerprint(ctx: AdapterContext) -> str:
    # Use the prompt templates, not the rendered messages: rendering inserts the per-run
    # workspace path, which would make every run draw a different outcome.
    payload = {
        "messages": [(m.role, m.content) for m in ctx.prompt.messages],
        "model": ctx.model.name,
        "parameters": ctx.prompt.parameters.model_dump(mode="json"),
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def _rng(ctx: AdapterContext) -> random.Random:
    key = f"{ctx.seed}|{ctx.variant_id}|{ctx.task.id}|{ctx.repetition}|{_fingerprint(ctx)}"
    return random.Random(int(hashlib.sha256(key.encode()).hexdigest()[:16], 16))


def _files(workspace: Path) -> list[str]:
    return sorted(p.relative_to(workspace).as_posix() for p in workspace.rglob("*") if p.is_file())


class _StepLimitReached(Exception):
    """Raised inside the mock when the next step would pass limits.max_steps_per_task."""


class MockAdapter:
    name = "mock"
    # The mock reports pi-style names for two tools; the rest are workbench names already.
    trace_names = {"bash": "shell", "edit": "edit_file"}

    def run(self, ctx: AdapterContext) -> AdapterOutcome:
        meta = ctx.variant.metadata
        success_rate = float(meta.get("mock_success_rate", 1.0))
        base_latency = float(meta.get("mock_latency_ms", 450))
        rng = _rng(ctx)
        succeed = rng.random() < success_rate
        solution: list[dict[str, Any]] = list(ctx.task.metadata.get("mock_solution", []))
        if not solution:
            succeed = False

        policy = ctx.recorder.policy
        recorder = ctx.recorder
        tokens_in = 0
        steps = 0

        def step() -> None:
            nonlocal steps
            steps += 1
            if steps > ctx.limits.max_steps_per_task:
                raise _StepLimitReached

        def llm(turn: int, output: str, stop: str = "tool_use") -> None:
            nonlocal tokens_in
            step()
            prompt_tokens = 300 + 40 * turn + rng.randint(0, 60)
            tokens_in += prompt_tokens
            span = recorder.start_span(
                f"llm_call: turn {turn}",
                SpanKind.LLM_CALL,
                parent=turn_span,
                detail=LLMCallDetail(
                    provider=ctx.model.provider,
                    model=ctx.model.name,
                    input_messages=(
                        [
                            MessagePreview(role=m.role, content=policy.preview(m.content) or "")
                            for m in ctx.messages
                        ]
                        if policy.capture_model_messages and turn == 1
                        else []
                    ),
                    output_preview=policy.preview(output),
                    parameters=ctx.prompt.parameters.model_dump(mode="json"),
                    input_tokens=prompt_tokens,
                    output_tokens=20 + rng.randint(0, 40),
                    stop_reason=stop,
                ),
            )
            ctx.clock.advance(base_latency * rng.uniform(0.6, 1.4))
            recorder.end_span(span)

        def tool(name: str, arguments: dict[str, Any], action) -> bool:
            step()
            span = recorder.start_span(f"tool_call: {name}", SpanKind.TOOL_CALL, parent=turn_span)
            ctx.clock.advance(rng.uniform(15, 80))
            try:
                result_text = action()
                is_error = False
            except OSError as exc:
                result_text = f"{type(exc).__name__}: {exc}"
                is_error = True
            span.detail = ToolCallDetail(
                tool_name=name,
                arguments=arguments,
                result_preview=policy.preview(result_text),
                is_error=is_error,
            )
            if is_error:
                span.fail(result_text)
            recorder.end_span(span)
            return not is_error

        turn_span = ctx.session_span
        try:
            # Turn 1: look around.
            turn_span = recorder.start_span("turn 1", SpanKind.OTHER, parent=ctx.session_span)
            llm(1, "I will list the workspace files first.")
            tool("list_files", {"path": "."}, lambda: "\n".join(_files(ctx.workspace)))
            recorder.end_span(turn_span)

            # Turn 2: act. On a failed draw the mock makes a plausible mistake instead.
            turn_span = recorder.start_span("turn 2", SpanKind.OTHER, parent=ctx.session_span)
            if succeed:
                llm(2, f"Applying {len(solution)} change(s) to complete the task.")
                for op in solution:
                    self._apply(op, ctx, tool)
            elif solution:
                mistake = rng.choice(["skip", "wrong_target", "partial"])
                llm(2, "Applying the change.")
                if mistake == "wrong_target":
                    op = dict(solution[0])
                    if "to" in op:
                        op["to"] = op["to"].replace(".", "_draft.", 1)
                    elif "path" in op:
                        op["path"] = op["path"].replace(".", "_draft.", 1)
                    self._apply(op, ctx, tool)
                elif mistake == "partial":
                    self._apply(solution[0], ctx, tool)
                    if len(solution) == 1:
                        tool("read_file", {"path": solution[0].get("path", ".")}, lambda: "(read)")
            else:
                llm(2, "No changes are needed.", stop="end_turn")
            recorder.end_span(turn_span)

            # Turn 3: report.
            turn_span = recorder.start_span("turn 3", SpanKind.OTHER, parent=ctx.session_span)
            summary = "Task complete." if succeed else "I made the change I believe was requested."
            llm(3, summary, stop="end_turn")
            recorder.end_span(turn_span)

        except _StepLimitReached:
            error = step_limit_error(ctx.limits.max_steps_per_task)
            # Close the interrupted turn now: evaluators read only ended spans.
            if turn_span is not ctx.session_span and turn_span.end_time is None:
                turn_span.fail(error)
                recorder.end_span(turn_span)
            return AdapterOutcome(exit_code=None, error=error, step_limited=True)

        ctx.session_span.attributes["mock_success_draw"] = succeed
        return AdapterOutcome(exit_code=0, final_output=summary)

    @staticmethod
    def _apply(op: dict[str, Any], ctx: AdapterContext, tool) -> None:
        kind = op.get("op")
        path = ctx.workspace / op.get("path", "")
        if kind == "rename":
            target = ctx.workspace / op["to"]

            def action() -> str:
                target.parent.mkdir(parents=True, exist_ok=True)
                path.rename(target)
                return f"renamed {op['path']} -> {op['to']}"

            tool("bash", {"command": f"mv {op['path']} {op['to']}"}, action)
        elif kind in {"write", "append"}:

            def action() -> str:
                path.parent.mkdir(parents=True, exist_ok=True)
                mode = "a" if kind == "append" else "w"
                with path.open(mode, encoding="utf-8") as fh:
                    fh.write(op.get("content", ""))
                return f"{kind} {op['path']} ({len(op.get('content', ''))} chars)"

            tool("write_file" if kind == "write" else "edit", {"path": op["path"]}, action)
        elif kind == "delete":

            def action() -> str:
                path.unlink()
                return f"deleted {op['path']}"

            tool("bash", {"command": f"rm {op['path']}"}, action)
        else:
            tool("unknown", {"op": kind}, lambda: (_ for _ in ()).throw(OSError(f"bad op {kind}")))
