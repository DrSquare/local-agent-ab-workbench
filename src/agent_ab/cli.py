"""CLI for Module 1 schema validation and inspection."""

from __future__ import annotations

import errno
import os
import sys
from pathlib import Path
from typing import Annotated

import typer
from rich.text import Text

from agent_ab.config import (
    ConfigLoadError,
    load_prompt_object,
    load_taskpack,
    validate_experiment_bundle,
)
from agent_ab.schemas.metrics import AGENTEVAL_METRIC_REGISTRY, MetricCategory, metric_names
from agent_ab.ui import console, data_table, failure, message_block, success

app = typer.Typer(help="Local offline A/B workbench CLI.", rich_markup_mode="rich")


@app.command("validate-experiment")
def validate_experiment_command(
    path: Annotated[Path, typer.Argument(help="Path to experiment YAML.")],
    include_prompts: Annotated[
        bool,
        typer.Option(
            "--include-prompts/--no-include-prompts", help="Validate referenced PromptObjects too."
        ),
    ] = True,
    include_taskpack: Annotated[
        bool,
        typer.Option(
            "--include-taskpack/--no-include-taskpack", help="Validate the referenced TaskPack too."
        ),
    ] = True,
) -> None:
    """Validate an experiment YAML file."""

    try:
        experiment, prompts, taskpack = validate_experiment_bundle(
            path,
            include_prompts=include_prompts,
            include_taskpack=include_taskpack,
        )
    except ConfigLoadError as exc:
        failure("Validation", str(exc))
        raise typer.Exit(code=1) from exc

    rows = [("Variants", ", ".join(experiment.agents))]
    if prompts:
        rows.append(
            ("Prompt objects", ", ".join(f"{k}: {v.id}@v{v.version}" for k, v in prompts.items()))
        )
    if taskpack:
        rows.append(
            ("TaskPack", f"{taskpack.id}@v{taskpack.version} ({len(taskpack.tasks)} tasks)")
        )
    success("experiment", experiment.name, rows)


@app.command("validate-prompt")
def validate_prompt_command(
    path: Annotated[Path, typer.Argument(help="Path to PromptObject YAML.")],
) -> None:
    """Validate a PromptObject YAML file."""

    try:
        prompt = load_prompt_object(path)
    except ConfigLoadError as exc:
        failure("Validation", str(exc))
        raise typer.Exit(code=1) from exc

    success(
        "prompt",
        f"{prompt.id}@v{prompt.version}",
        [
            ("Model", f"{prompt.model.provider}/{prompt.model.name}"),
            ("Variables", ", ".join(prompt.variables) or "(none)"),
            ("Enabled tools", ", ".join(prompt.enabled_tool_names()) or "(none)"),
        ],
    )


@app.command("validate-taskpack")
def validate_taskpack_command(
    path: Annotated[Path, typer.Argument(help="Path to TaskPack YAML.")],
) -> None:
    """Validate a TaskPack YAML file."""

    try:
        taskpack = load_taskpack(path)
    except ConfigLoadError as exc:
        failure("Validation", str(exc))
        raise typer.Exit(code=1) from exc

    success(
        "taskpack",
        f"{taskpack.id}@v{taskpack.version}",
        [
            ("Tasks", str(len(taskpack.tasks))),
            ("Task IDs", ", ".join(task.id for task in taskpack.tasks)),
        ],
    )


@app.command("metrics")
def metrics_command(
    category: Annotated[
        MetricCategory | None, typer.Option(help="Optional metric category filter.")
    ] = None,
) -> None:
    """List built-in AgentEval-inspired metrics."""

    table = data_table(
        "Built-in metric registry",
        ["Name", "Category", "Direction", "Default", "Source", "Description"],
        wide="Description",
    )

    for name in metric_names():
        metric = AGENTEVAL_METRIC_REGISTRY[name]
        if category and metric.category != category:
            continue
        table.add_row(
            Text(metric.name, style="accent"),
            str(metric.category),
            str(metric.direction),
            "yes" if metric.enabled_by_default else "no",
            str(metric.source),
            metric.description,
        )
    console.print(table)


@app.command("render-prompt")
def render_prompt_command(
    path: Annotated[Path, typer.Argument(help="Path to PromptObject YAML.")],
    var: Annotated[
        list[str] | None,
        typer.Option("--var", help="Template variable as key=value. May be repeated."),
    ] = None,
) -> None:
    """Render prompt messages using key=value variables."""

    try:
        prompt = load_prompt_object(path)
    except ConfigLoadError as exc:
        failure("Validation", str(exc))
        raise typer.Exit(code=1) from exc

    variables: dict[str, str] = {}
    for item in var or []:
        if "=" not in item:
            failure("Invalid --var", f"{item!r}: expected key=value.")
            raise typer.Exit(code=1)
        key, value = item.split("=", 1)
        variables[key] = value

    try:
        messages = prompt.render_messages(variables)
    except ValueError as exc:
        failure("Render", str(exc))
        raise typer.Exit(code=1) from exc

    for message in messages:
        message_block(message.role, message.content)


def _is_closed_pipe(exc: OSError) -> bool:
    # Windows reports a closed pipe as OSError EINVAL instead of BrokenPipeError.
    return isinstance(exc, BrokenPipeError) or exc.errno in {errno.EPIPE, errno.EINVAL}


def _discard_stdout() -> None:
    # Point stdout at devnull so the interpreter's final flush does not fail again.
    devnull = os.open(os.devnull, os.O_WRONLY)
    os.dup2(devnull, sys.stdout.fileno())


def main() -> None:
    """Console-script entry point; exits quietly when the reader closes the pipe early."""

    try:
        app()
    except OSError as exc:
        if not _is_closed_pipe(exc):
            raise
        _discard_stdout()
        raise SystemExit(0) from None
    finally:
        try:
            sys.stdout.flush()
        except OSError:
            _discard_stdout()


if __name__ == "__main__":
    main()
