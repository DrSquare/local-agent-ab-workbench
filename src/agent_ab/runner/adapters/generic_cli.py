"""Run any command-line agent once per task: locally, in Docker, or in a Kubernetes pod.

The command comes from a harness profile (``variant.harness``: pi, openclaw, hermes, or your
own YAML file) or from ``variant.command``. Placeholders are filled per task run; see
``agent_ab.schemas.harness.PLACEHOLDERS``. Paths are the ones the agent sees, so in a
container ``{workspace}`` is ``/workspace``.

Commands are never passed through a shell. If the command uses no prompt-file placeholder,
the user prompt is sent on stdin.
"""

from __future__ import annotations

import json
import os
import queue
import shlex
import shutil
import subprocess
import threading
import time

from agent_ab.runner.adapters.agent_events import make_ingestor
from agent_ab.runner.adapters.base import (
    AdapterContext,
    AdapterOutcome,
    count_steps,
    step_limit_error,
)
from agent_ab.runner.sandbox import SandboxError, open_sandbox
from agent_ab.schemas.harness import (
    SPLICE_EXTRA_ARGS,
    SPLICE_TOOL_ARGS,
    HarnessOptions,
    HarnessProfile,
    ResolvedTools,
    format_tools,
)
from agent_ab.telemetry.recorder import redact
from agent_ab.telemetry.schemas import SpanKind

_FILE_PLACEHOLDERS = ("{system_prompt_file}", "{user_prompt_file}", "{prompt_file}")
_STDOUT_KEEP = 200_000
_DEFAULT_ENDPOINTS = {"ollama": "http://localhost:11434"}


def fill(arg: str, values: dict[str, str]) -> str:
    for key, value in values.items():
        arg = arg.replace("{" + key + "}", value)
    return arg


def split_command(command: str) -> list[str]:
    argv = shlex.split(command, posix=os.name != "nt")
    if not argv:
        raise ValueError("command is empty")
    out = []
    for arg in argv:
        if os.name == "nt" and len(arg) >= 2 and arg[0] == arg[-1] and arg[0] in "\"'":
            arg = arg[1:-1]
        out.append(arg)
    return out


def build_argv(command: str, values: dict[str, str]) -> list[str]:
    """Split ``command``, fill placeholders and resolve the executable on PATH."""

    out = [fill(arg, values) for arg in split_command(command)]
    exe = shutil.which(out[0])
    if exe is None:
        raise FileNotFoundError(f"agent executable not found on PATH: {out[0]}")
    out[0] = exe
    return out


def command_template(
    harness: HarnessProfile | None,
    command: str | None,
    options: HarnessOptions | None,
    tools: ResolvedTools | None,
) -> list[str]:
    """The argument list before placeholders are filled (tool and extra args spliced in)."""

    if harness is None:
        return split_command(command or "")
    tool_args: list[str] = []
    spec = harness.tools
    if spec is not None and tools is not None and tools.configured:
        if tools.passed:
            tool_args = list(spec.args)
        elif tools.mode == "allow":
            tool_args = list(spec.none_args)
    extra_args = list(options.extra_args) if options else []
    out: list[str] = []
    spliced_tools = spliced_extra = False
    for arg in harness.command:
        if arg == SPLICE_TOOL_ARGS:
            out += tool_args
            spliced_tools = True
        elif arg == SPLICE_EXTRA_ARGS:
            out += extra_args
            spliced_extra = True
        else:
            out.append(arg)
    if not spliced_tools:
        out += tool_args
    if not spliced_extra:
        out += extra_args
    return out


def default_endpoint(provider: str, endpoint: str | None) -> str:
    return (endpoint or _DEFAULT_ENDPOINTS.get(provider, "")).rstrip("/")


def preview_command(
    harness: HarnessProfile | None,
    command: str | None,
    options: HarnessOptions | None,
    tools: ResolvedTools | None,
    model_name: str,
    provider: str,
    endpoint: str | None,
) -> list[str]:
    """The command a variant would run, with per-run paths shown as <name>."""

    values = {
        "model": model_name,
        "provider": provider,
        "endpoint": default_endpoint(provider, endpoint),
        "tools": format_tools(tools.passed, harness.tools if harness else None) if tools else "",
    }
    for name in (
        "workspace",
        "state_dir",
        "system_prompt_file",
        "user_prompt_file",
        "prompt_file",
        "tools_json_file",
        "task_id",
    ):
        values[name] = f"<{name}>"
    return [fill(a, values) for a in command_template(harness, command, options, tools)]


class GenericCliAdapter:
    name = "generic_cli"

    def run(self, ctx: AdapterContext) -> AdapterOutcome:
        variant = ctx.variant
        harness = ctx.harness
        options = variant.harness_options
        tools = ctx.tools
        system_text = "\n\n".join(m.content for m in ctx.messages if m.role != "user")
        user_text = "\n\n".join(m.content for m in ctx.messages if m.role == "user")
        files = {
            "system_prompt_file": ("system_prompt.md", system_text),
            "user_prompt_file": ("user_prompt.md", user_text),
            "prompt_file": ("prompt.md", "\n\n".join(t for t in (system_text, user_text) if t)),
            "tools_json_file": (
                "tools.json",
                json.dumps(list(tools.specs) if tools else [], indent=2),
            ),
        }
        for name, content in files.values():
            (ctx.scratch_dir / name).write_text(content, encoding="utf-8")
        state_dir = ctx.scratch_dir / "state"
        state_dir.mkdir(exist_ok=True)

        sandbox = open_sandbox(
            ctx.sandbox,
            workspace=ctx.workspace,
            scratch=ctx.scratch_dir,
            base_dir=ctx.base_dir,
            run_id=ctx.run_id,
            task_id=ctx.task.id,
            variant_id=ctx.variant_id,
            max_seconds=ctx.limits.max_seconds_per_task,
            offline=ctx.offline,
        )
        ctx.session_span.attributes.update(sandbox.describe())
        if harness is not None:
            ctx.session_span.attributes["harness"] = harness.id
        if tools is not None and tools.configured:
            ctx.session_span.attributes["tools"] = list(tools.enabled)
            ctx.session_span.attributes["tools_native"] = list(tools.passed)
            if tools.dropped:
                ctx.session_span.attributes["tools_not_mapped"] = list(tools.dropped)

        provider = str(ctx.model.provider)
        values = {
            "model": ctx.model.name,
            "provider": provider,
            "endpoint": sandbox.endpoint(default_endpoint(provider, ctx.model.endpoint)),
            "workspace": sandbox.agent_workspace,
            "state_dir": sandbox.agent_path(state_dir),
            "tools": format_tools(tools.passed, harness.tools if harness else None)
            if tools
            else "",
            "task_id": ctx.task.id,
        }
        for key, (name, _) in files.items():
            values[key] = sandbox.agent_path(ctx.scratch_dir / name)

        try:
            template = command_template(harness, variant.command, options, tools)
            argv = sandbox.resolve_executable([fill(a, values) for a in template])
            env = self._env(ctx, harness, values, sandbox)
            ingestor = make_ingestor(self._output(ctx), ctx.recorder, ctx.session_span)
        except (FileNotFoundError, ValueError, SandboxError, OSError) as exc:
            return AdapterOutcome(exit_code=None, error=str(exc))
        uses_files = any(p in arg for arg in template for p in _FILE_PLACEHOLDERS)

        outcome: AdapterOutcome | None = None
        sandbox.cancel = ctx.cancel  # lets a slow setup step (an image pull) stop early
        try:
            if sandbox.kind == "local":
                sandbox.prepare(env)
            else:
                with ctx.recorder.span(f"sandbox_setup: {sandbox.kind}", SpanKind.OTHER) as setup:
                    setup.attributes.update(sandbox.describe())
                    try:
                        sandbox.prepare(env)
                    except SandboxError as exc:
                        setup.fail(str(exc))
                        outcome = AdapterOutcome(
                            exit_code=None, error=str(exc), argv=[redact(a) for a in argv]
                        )
            if outcome is None and ctx.cancel.is_set():
                # Cancelled during a slow sandbox setup: don't start the agent.
                outcome = AdapterOutcome(exit_code=None, error="cancelled", cancelled=True)
            if outcome is None:
                outcome = self._execute(ctx, sandbox, argv, env, user_text, uses_files, ingestor)
        finally:
            try:
                sandbox.finish(failed=outcome is None or bool(outcome.error))
            except (SandboxError, OSError) as exc:
                message = f"could not copy the workspace back from the sandbox: {exc}"
                if outcome is None:
                    outcome = AdapterOutcome(exit_code=None, error=message)
                else:
                    outcome.error = outcome.error or message
            digest = getattr(sandbox, "image_digest", None)
            if digest:
                ctx.session_span.attributes["image_digest"] = digest
        return outcome

    @staticmethod
    def _output(ctx: AdapterContext) -> str | None:
        options = ctx.variant.harness_options
        if options is not None and options.output:
            return str(options.output)
        if ctx.harness is not None:
            return str(ctx.harness.output)
        return ctx.variant.metadata.get("trace_ingest")

    @staticmethod
    def _env(ctx: AdapterContext, harness, values: dict[str, str], sandbox) -> dict[str, str]:
        env: dict[str, str] = {}
        if harness is not None:
            env.update({k: fill(v, values) for k, v in harness.env.items()})
        for index, (key, raw) in enumerate(ctx.variant.env.items()):
            value = fill(raw, values)
            candidate = (ctx.base_dir / value).resolve() if value else None
            if candidate is not None and candidate.exists():
                value = sandbox.stage(candidate, f"{index}-{key.lower()}")
            env[key] = value
        env["AGENT_AB_WORKSPACE"] = values["workspace"]
        env["AGENT_AB_TOOLS_FILE"] = values["tools_json_file"]
        return env

    def _execute(self, ctx, sandbox, argv, env, user_text, uses_files, ingestor) -> AdapterOutcome:
        proc = sandbox.start(argv, env, stdin=not uses_files)
        if proc.stdin is not None:
            stdin = proc.stdin

            def feed_stdin() -> None:
                # On its own thread: an agent that never reads a prompt larger than the
                # pipe buffer would block this write, and with it the timeout and cancel
                # checks below. Stopping the process breaks the pipe and ends the thread.
                try:
                    if not uses_files:
                        stdin.write(user_text)
                    stdin.close()
                except (OSError, ValueError):
                    pass

            threading.Thread(target=feed_stdin, name="agent-stdin", daemon=True).start()

        lines: queue.Queue[str | None] = queue.Queue()
        stderr_chunks: list[str] = []

        def pump_stdout() -> None:
            assert proc.stdout is not None
            for line in proc.stdout:
                lines.put(line)
            lines.put(None)

        def pump_stderr() -> None:
            assert proc.stderr is not None
            for line in proc.stderr:
                stderr_chunks.append(line)

        threading.Thread(target=pump_stdout, daemon=True).start()
        stderr_thread = threading.Thread(target=pump_stderr, daemon=True)
        stderr_thread.start()

        deadline = time.monotonic() + ctx.limits.max_seconds_per_task
        stdout_parts: list[str] = []
        kept = 0
        timed_out = cancelled = step_limited = False
        max_steps = ctx.limits.max_steps_per_task
        while True:
            if ctx.cancel.is_set():
                cancelled = True
                sandbox.stop(proc)
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                sandbox.stop(proc)
                break
            try:
                line = lines.get(timeout=min(0.25, remaining))
            except queue.Empty:
                continue
            if line is None:
                break
            if kept < _STDOUT_KEEP:
                stdout_parts.append(line)
                kept += len(line)
            if ingestor is not None:
                ingestor.feed(line, ctx.clock.now())
                # Steps are only visible through an event stream; text output can't be limited.
                if count_steps(ctx.recorder) > max_steps:
                    step_limited = True
                    sandbox.stop(proc)
                    break

        try:
            exit_code: int | None = proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            sandbox.stop(proc)
            exit_code = None
        stderr_thread.join(timeout=2)
        if ingestor is not None:
            ingestor.close(ctx.clock.now())

        stdout = "".join(stdout_parts)
        stderr = "".join(stderr_chunks)
        if ingestor is not None:
            final_output = ingestor.final_output
            if ingestor.model:
                ctx.session_span.attributes["reported_model"] = ingestor.model
        else:
            final_output = stdout.strip()[-4000:] or None
        (ctx.scratch_dir / "stdout.txt").write_text(stdout, encoding="utf-8")
        (ctx.scratch_dir / "stderr.txt").write_text(stderr, encoding="utf-8")

        error = None
        if timed_out:
            error = f"timed out after {ctx.limits.max_seconds_per_task}s"
        elif cancelled:
            error = "cancelled"
        elif step_limited:
            error = step_limit_error(max_steps)
        elif exit_code not in (0, None):
            tail = stderr.strip().splitlines()[-1:] or ["(no stderr)"]
            error = f"exit code {exit_code}: {tail[0][:300]}"
        elif getattr(ingestor, "error", None):
            error = f"agent reported an error: {str(ingestor.error)[:300]}"
        return AdapterOutcome(
            exit_code=None if timed_out or cancelled or step_limited else exit_code,
            timed_out=timed_out,
            cancelled=cancelled,
            step_limited=step_limited,
            final_output=final_output,
            error=error,
            argv=[redact(a) for a in argv],
            stderr=stderr,
        )
