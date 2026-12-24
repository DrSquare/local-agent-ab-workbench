"""Run any command-line agent once per task.

``variant.command`` is split into arguments (never passed through a shell), then these
placeholders are substituted inside each argument:

    {model}               effective model name (variant model_override, else the prompt's)
    {provider}            effective model provider
    {workspace}           absolute path of the task workspace (also the working directory)
    {system_prompt_file}  file holding the rendered system + developer messages
    {user_prompt_file}    file holding the rendered user messages

If the command uses neither prompt-file placeholder, the user prompt is sent on stdin.
Set ``variant.metadata.trace_ingest: pi_json`` (with ``--mode json`` in the command) to turn
pi's event stream into model-call and tool-call spans.
"""

from __future__ import annotations

import contextlib
import os
import queue
import shlex
import shutil
import signal
import subprocess
import threading
import time

from agent_ab.runner.adapters.base import AdapterContext, AdapterOutcome
from agent_ab.runner.adapters.pi_events import PiEventIngestor
from agent_ab.telemetry.recorder import redact

PLACEHOLDERS = ("model", "provider", "workspace", "system_prompt_file", "user_prompt_file")
_STDOUT_KEEP = 200_000


def build_argv(command: str, values: dict[str, str]) -> list[str]:
    argv = shlex.split(command, posix=os.name != "nt")
    if not argv:
        raise ValueError("command is empty")
    out = []
    for arg in argv:
        if os.name == "nt" and len(arg) >= 2 and arg[0] == arg[-1] and arg[0] in "\"'":
            arg = arg[1:-1]
        for key, value in values.items():
            arg = arg.replace("{" + key + "}", value)
        out.append(arg)
    exe = shutil.which(out[0])
    if exe is None:
        raise FileNotFoundError(f"agent executable not found on PATH: {out[0]}")
    out[0] = exe
    return out


def _kill_tree(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
            capture_output=True,
            check=False,
        )
    else:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)


class GenericCliAdapter:
    name = "generic_cli"

    def run(self, ctx: AdapterContext) -> AdapterOutcome:
        command = ctx.variant.command or ""
        system_text = "\n\n".join(m.content for m in ctx.messages if m.role != "user")
        user_text = "\n\n".join(m.content for m in ctx.messages if m.role == "user")
        system_file = ctx.scratch_dir / "system_prompt.md"
        user_file = ctx.scratch_dir / "user_prompt.md"
        system_file.write_text(system_text, encoding="utf-8")
        user_file.write_text(user_text, encoding="utf-8")
        values = {
            "model": ctx.model.name,
            "provider": str(ctx.model.provider),
            "workspace": str(ctx.workspace),
            "system_prompt_file": str(system_file),
            "user_prompt_file": str(user_file),
        }
        try:
            argv = build_argv(command, values)
        except (FileNotFoundError, ValueError) as exc:
            return AdapterOutcome(exit_code=None, error=str(exc))
        uses_files = "{system_prompt_file}" in command or "{user_prompt_file}" in command

        env = os.environ.copy()
        for key, value in ctx.variant.env.items():
            candidate = (ctx.base_dir / value).resolve()
            env[key] = str(candidate) if candidate.exists() else value

        ingest = ctx.variant.metadata.get("trace_ingest")
        ingestor = (
            PiEventIngestor(recorder=ctx.recorder, session=ctx.session_span)
            if ingest == "pi_json"
            else None
        )

        popen_kwargs: dict = {}
        if os.name == "nt":
            popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            popen_kwargs["start_new_session"] = True
        proc = subprocess.Popen(
            argv,
            cwd=ctx.workspace,
            env=env,
            stdin=subprocess.DEVNULL if uses_files else subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            **popen_kwargs,
        )
        if not uses_files and proc.stdin is not None:
            try:
                proc.stdin.write(user_text)
                proc.stdin.close()
            except OSError:
                pass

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
        timed_out = cancelled = False
        while True:
            if ctx.cancel.is_set():
                cancelled = True
                _kill_tree(proc)
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                _kill_tree(proc)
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

        try:
            exit_code: int | None = proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            _kill_tree(proc)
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
        elif exit_code not in (0, None):
            tail = stderr.strip().splitlines()[-1:] or ["(no stderr)"]
            error = f"exit code {exit_code}: {tail[0][:300]}"
        return AdapterOutcome(
            exit_code=None if timed_out or cancelled else exit_code,
            timed_out=timed_out,
            cancelled=cancelled,
            final_output=final_output,
            error=error,
            argv=[redact(a) for a in argv],
            stderr=stderr,
        )
