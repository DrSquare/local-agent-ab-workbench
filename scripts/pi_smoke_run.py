"""Smoke-test the workbench contracts with a real CLI coding agent (pi).

This is a throwaway harness, not part of the agent_ab package: Modules 1-2 only define
schemas. It exercises the contracts end to end so their gaps show up before Module 3/4.

For every variant x task x repetition it:
  1. validates the experiment bundle with agent_ab.config,
  2. copies the task fixture into a fresh temp workspace,
  3. renders the variant's PromptObject (task_query, workspace_path),
  4. runs the variant's `command` in the workspace with limits.max_seconds_per_task,
  5. evaluates the task's declarative validators against the workspace,
  6. appends one JSON line per run to runs/pi_smoke/results.jsonl.

Usage:
  python scripts/pi_smoke_run.py experiments/pi_smoke.yaml [--keep-workspaces]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent_ab.config import ConfigLoadError, validate_experiment_bundle  # noqa: E402
from agent_ab.schemas.task import TaskValidator  # noqa: E402
from agent_ab.ui import console, data_table, failure  # noqa: E402


def check_validator(validator: TaskValidator, workspace: Path) -> tuple[str, str]:
    """Return (status, detail) where status is pass, fail or skipped."""

    if validator.type.startswith("custom."):
        return "skipped", "custom validators are not executable yet"
    target = workspace / validator.path  # type: ignore[operator]
    if validator.type == "file_exists":
        return ("pass", "") if target.is_file() else ("fail", "file missing")
    if validator.type == "file_not_exists":
        return ("pass", "") if not target.exists() else ("fail", "file still present")
    if not target.is_file():
        return "fail", "file missing"
    text = target.read_text(encoding="utf-8", errors="replace")
    if validator.type == "file_contains":
        return ("pass", "") if validator.contains in text else ("fail", "text not found")
    if validator.type == "file_not_contains":
        return ("pass", "") if validator.contains not in text else ("fail", "text present")
    if validator.type == "file_matches_regex":
        return ("pass", "") if re.search(validator.pattern or "", text) else ("fail", "no match")
    return "skipped", f"unhandled type {validator.type}"


def build_argv(command: str, system_file: Path, user_file: Path) -> list[str]:
    """Split the variant command and attach the rendered prompt as files.

    Prompts go through files because multi-line arguments do not survive Windows .cmd shims.
    """

    argv = shlex.split(command, posix=os.name != "nt")
    exe = shutil.which(argv[0])
    if exe is None:
        raise FileNotFoundError(f"agent executable not found on PATH: {argv[0]}")
    return [exe, *argv[1:], "--append-system-prompt", str(system_file), f"@{user_file}"]


def run(experiment_path: Path, keep: bool) -> int:
    try:
        experiment, prompts, taskpack = validate_experiment_bundle(experiment_path)
    except ConfigLoadError as exc:
        failure("Validation", str(exc))
        return 1
    assert taskpack is not None
    exp_dir = experiment_path.resolve().parent
    taskpack_dir = experiment.taskpack_path(exp_dir).resolve().parent
    out_dir = ROOT / "runs" / "pi_smoke"
    out_dir.mkdir(parents=True, exist_ok=True)
    results_file = out_dir / "results.jsonl"
    timeout = experiment.limits.max_seconds_per_task

    table = data_table(
        f"{experiment.name}: pi smoke run",
        ["Variant", "Task", "Rep", "Exit", "Seconds", "Validators", "Success", "Notes"],
        wide="Notes",
    )
    rows: list[dict] = []
    for variant_id, variant in experiment.agents.items():
        prompt = prompts[variant_id]
        env = os.environ.copy()
        for key, value in variant.env.items():
            candidate = (exp_dir / value).resolve()
            env[key] = str(candidate) if candidate.exists() else value
        for task in taskpack.tasks:
            for rep in range(1, experiment.repetitions + 1):
                run_dir = Path(tempfile.mkdtemp(prefix=f"agentab_{variant_id}_{task.id}_"))
                workspace = run_dir / "workspace"
                shutil.copytree(taskpack_dir / task.workspace.fixture, workspace)
                messages = prompt.render_messages(
                    {"task_query": task.query, "workspace_path": str(workspace)}
                )
                system_text = "\n\n".join(m.content for m in messages if m.role != "user")
                user_text = "\n\n".join(m.content for m in messages if m.role == "user")
                system_file = run_dir / "system.md"
                user_file = run_dir / "user.md"
                system_file.write_text(system_text, encoding="utf-8")
                user_file.write_text(user_text, encoding="utf-8")

                argv = build_argv(variant.command or "", system_file, user_file)
                started = time.perf_counter()
                note = ""
                try:
                    proc = subprocess.run(
                        argv,
                        cwd=workspace,
                        env=env,
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=timeout,
                    )
                    exit_code: int | str = proc.returncode
                    stdout, stderr = proc.stdout, proc.stderr
                except subprocess.TimeoutExpired as exc:
                    exit_code = "timeout"
                    stdout = exc.stdout if isinstance(exc.stdout, str) else ""
                    stderr = exc.stderr if isinstance(exc.stderr, str) else ""
                    note = f"killed after {timeout}s"
                seconds = time.perf_counter() - started

                checks = [
                    {"type": v.type, "path": v.path, "status": s, "detail": d}
                    for v in task.validators
                    for s, d in [check_validator(v, workspace)]
                ]
                passed = sum(c["status"] == "pass" for c in checks)
                scored = sum(c["status"] != "skipped" for c in checks)
                success = exit_code == 0 and scored > 0 and passed == scored
                if not note:
                    fails = [
                        f"{c['type']}({c['path']}): {c['detail']}"
                        for c in checks
                        if c["status"] == "fail"
                    ]
                    note = "; ".join(fails) or (stderr.strip().splitlines() or [""])[-1][:120]

                (run_dir / "stdout.txt").write_text(stdout or "", encoding="utf-8")
                (run_dir / "stderr.txt").write_text(stderr or "", encoding="utf-8")
                record = {
                    "timestamp": datetime.now(UTC).isoformat(),
                    "experiment": experiment.name,
                    "variant": variant_id,
                    "label": variant.label,
                    "prompt_object": f"{prompt.id}@v{prompt.version}",
                    "task": task.id,
                    "repetition": rep,
                    "exit_code": exit_code,
                    "latency_ms": round(seconds * 1000),
                    "validators": checks,
                    "validator_pass_rate": passed / scored if scored else None,
                    "task_success": success,
                    "agent_stdout_tail": (stdout or "")[-2000:],
                    "run_dir": str(run_dir) if keep else None,
                }
                with results_file.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(record) + "\n")
                rows.append(record)
                table.add_row(
                    variant_id,
                    task.id,
                    str(rep),
                    str(exit_code),
                    f"{seconds:.1f}",
                    f"{passed}/{scored}",
                    "[ok]yes[/ok]" if success else "[error]no[/error]",
                    note,
                )
                if not keep:
                    shutil.rmtree(run_dir, ignore_errors=True)

    console.print(table)
    for variant_id in experiment.agents:
        runs = [r for r in rows if r["variant"] == variant_id]
        rate = sum(r["task_success"] for r in runs) / len(runs) if runs else 0.0
        console.print(
            f"[label]{variant_id} task_success:[/label] [value]{rate:.2f}[/value] ({len(runs)} runs)"
        )
    console.print(f"[label]Results appended to[/label] [value]{results_file}[/value]")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("experiment", type=Path)
    parser.add_argument("--keep-workspaces", action="store_true")
    args = parser.parse_args()
    return run(args.experiment, args.keep_workspaces)


if __name__ == "__main__":
    raise SystemExit(main())
