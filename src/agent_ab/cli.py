"""agent-ab CLI: validate configs, run experiments, inspect runs, and serve the GUI."""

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
    builtin_harnesses,
    load_harness,
    load_prompt_object,
    load_taskpack,
    resolve_variant_harnesses,
    validate_experiment_bundle,
)
from agent_ab.schemas.evaluators import DEEPEVAL_CATALOG
from agent_ab.schemas.metrics import AGENTEVAL_METRIC_REGISTRY, MetricCategory, metric_names
from agent_ab.ui import console, data_table, err_console, failure, message_block, success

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
    evaluators = [m for m in experiment.metrics.selected if m.startswith(("deepeval.", "custom."))]
    if evaluators:
        rows.append(("Evaluators", ", ".join(evaluators)))
    judges = experiment.metrics.used_judges()
    if judges:
        rows.append(("Judges", ", ".join(f"{n}: {j.label}" for n, j in judges.items())))
    dropped: list[str] = []
    if prompts:
        rows += _variant_rows(experiment, prompts, path.parent, dropped)
    success("experiment", experiment.name, rows)
    for note in dropped:
        err_console.print(Text(f"warning: {note}"), soft_wrap=True)
    for name, judge in experiment.metrics.judges.items():
        if judge.api_key is not None:
            err_console.print(
                Text(
                    f"warning: judge '{name}' has an inline api_key, stored in plain text in "
                    f"{path}. Prefer api_key_env and keep the key in an environment variable."
                ),
                soft_wrap=True,
            )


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

    deepeval_table = data_table(
        "deepeval metrics (select as deepeval.<name>; needs the eval extra)",
        ["Name", "Category", "Judge", "Needs", "Options", "Description"],
        wide="Description",
    )
    for spec in DEEPEVAL_CATALOG.values():
        if category and spec.category != category:
            continue
        deepeval_table.add_row(
            Text(f"deepeval.{spec.name}", style="accent"),
            str(spec.category.value),
            "yes" if spec.needs_judge else "no",
            ", ".join(spec.fields) or "-",
            ", ".join(spec.options) or "-",
            spec.description,
        )
    console.print(deepeval_table)


def _variant_rows(experiment, prompts, base_dir: Path, notes: list[str]) -> list[tuple[str, str]]:
    """One line per CLI variant: harness, sandbox, tools, and the command it will run."""

    from agent_ab.runner.adapters.generic_cli import preview_command
    from agent_ab.schemas.sandbox import sandbox_kind

    rows: list[tuple[str, str]] = []
    resolved = resolve_variant_harnesses(experiment, prompts, base_dir)
    for vid, (profile, tools) in resolved.items():
        variant = experiment.agents[vid]
        if variant.adapter == "mock":
            continue
        model = variant.model_override or prompts[vid].model
        where = sandbox_kind(experiment.sandbox_for(vid))
        if tools.configured:
            names = ", ".join(tools.passed) or "none"
            tool_text = f"deny {names}" if tools.mode == "deny" else names
        else:
            tool_text = "harness defaults"
        rows.append(
            (
                f"Agent {vid}",
                f"{profile.id if profile else 'command'} · {where} · tools: {tool_text}",
            )
        )
        argv = preview_command(
            profile,
            variant.command,
            variant.harness_options,
            tools,
            model.name,
            str(model.provider),
            model.endpoint,
        )
        rows.append((f"Command {vid}", " ".join(argv)))
        if tools.dropped:
            agent = profile.id if profile else "the agent"
            what = (
                f"blocked but {agent} cannot switch them off"
                if tools.mode == "deny"
                else f"enabled but not passed to {agent}"
            )
            notes.append(
                f"variant {vid}: {', '.join(tools.dropped)} {what} (no {agent} name). Map them "
                "with harness_options.tool_map; the trace scan still flags their use."
            )
    return rows


@app.command("harnesses")
def harnesses_command(
    name: Annotated[
        str | None, typer.Argument(help="Show one profile in full (built-in name or path).")
    ] = None,
) -> None:
    """List built-in agent harness profiles (pi, openclaw, hermes), or show one."""

    if name is not None:
        try:
            profile = load_harness(name, Path.cwd())
        except ConfigLoadError as exc:
            failure("Harness", str(exc))
            raise typer.Exit(code=1) from exc
        rows = [
            ("Command", " ".join(profile.command)),
            ("Output", str(profile.output)),
            ("Verified", profile.verified or "-"),
        ]
        if profile.env:
            rows.append(("Env", ", ".join(f"{k}={v}" for k, v in profile.env.items())))
        if profile.tools:
            t = profile.tools
            rows.append(("Tools", f"{t.mode} via {' '.join(t.args) or '-'}"))
            rows.append(("Tool map", ", ".join(f"{k}->{v}" for k, v in t.map.items()) or "-"))
            rows.append(("Native tools", ", ".join(t.native) or "-"))
        success("harness", profile.id, rows)
        return
    table = data_table(
        "Agent harness profiles (use as agents.<id>.harness)",
        ["Name", "Output", "Tools", "Description"],
        wide="Description",
    )
    for key in builtin_harnesses():
        profile = load_harness(key, Path.cwd())
        tools = f"{profile.tools.mode}: {', '.join(profile.tools.native)}" if profile.tools else "-"
        table.add_row(
            Text(profile.id, style="accent"),
            str(profile.output),
            tools,
            profile.description or "",
        )
    console.print(table)


@app.command("doctor")
def doctor_command(
    path: Annotated[Path, typer.Argument(help="Path to experiment YAML.")],
) -> None:
    """Check that each variant's agent, sandbox and model endpoint are ready to run."""

    from agent_ab.runner.doctor import diagnose

    try:
        checks = diagnose(path)
    except ConfigLoadError as exc:
        failure("Doctor", str(exc))
        raise typer.Exit(code=1) from exc
    table = data_table(f"Doctor: {path}", ["Variant", "Check", "Status", "Detail"], wide="Detail")
    styles = {"ok": "ok", "warn": "warn", "fail": "error"}
    for check in checks:
        table.add_row(
            Text(check.variant, style="accent"),
            check.name,
            Text(check.status.upper(), style=styles[check.status]),
            Text(check.detail),
        )
    console.print(table)
    failed = sum(c.status == "fail" for c in checks)
    warned = sum(c.status == "warn" for c in checks)
    console.print(Text(f"{failed} failed, {warned} warnings, {len(checks)} checks"))
    if failed:
        raise typer.Exit(code=1)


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


def _store_for(experiment_path: Path | None, runs_dir: Path | None):
    from agent_ab.config import load_experiment
    from agent_ab.telemetry.store import TraceStore

    if runs_dir is not None:
        return TraceStore(runs_dir)
    if experiment_path is not None:
        artifacts = load_experiment(experiment_path).artifacts
        return TraceStore(Path(artifacts.root), Path(artifacts.sqlite_path))
    return TraceStore(Path("runs"))


@app.command("run")
def run_command(
    path: Annotated[Path, typer.Argument(help="Path to experiment YAML.")],
    variant: Annotated[
        list[str] | None, typer.Option("--variant", "-v", help="Variant id to run. May repeat.")
    ] = None,
    task: Annotated[
        list[str] | None, typer.Option("--task", "-t", help="Task id to run. May repeat.")
    ] = None,
    repetitions: Annotated[
        int | None, typer.Option("--repetitions", "-n", min=1, help="Override repetitions.")
    ] = None,
    runs_dir: Annotated[
        Path | None,
        typer.Option(help="Trace store directory (default: experiment artifacts.root)."),
    ] = None,
) -> None:
    """Run an experiment's variants over its taskpack and store traces (Module 4)."""

    from agent_ab.runner import ExperimentRunner

    try:
        store = _store_for(path, runs_dir)
        runner = ExperimentRunner(path, store)
        jobs = runner.plan(variant, task, repetitions)
    except (ConfigLoadError, ValueError) as exc:
        failure("Run", str(exc))
        raise typer.Exit(code=1) from exc

    console.print(Text(f"Running {runner.experiment.name}: {len(jobs)} task runs"))
    if any(e.engine != "code" for e in runner.evaluators.evaluators):
        console.print(
            Text("Loading deepeval for judge metrics; the first import can take a few minutes.")
        )

    def progress(done: int, total: int, result) -> None:
        mark = "pass" if result.task_success else "FAIL"
        note = f"  {result.error}" if result.error else ""
        console.print(
            Text(
                f"[{done}/{total}] {mark}  {result.variant} {result.task_id} "
                f"rep {result.repetition}  {result.latency_ms / 1000:.2f}s{note}"
            )
        )

    info, summary = runner.run(
        variants=variant, task_ids=task, repetitions=repetitions, on_progress=progress
    )
    _print_summary(summary)
    console.print(Text(f"Run {info.run_id} {info.status}; traces in {store.run_dir(info.run_id)}"))
    if info.status != "completed":
        raise typer.Exit(code=1)


def _print_summary(summary) -> None:
    if summary is None:
        return
    variants = list(summary.variants)
    table = data_table(f"Run summary: {summary.experiment}", ["Metric", *variants], wide=None)
    names = list(summary.variants[variants[0]].metrics) if variants else []
    for name in names:
        unit = summary.variants[variants[0]].metrics[name].unit
        cells = []
        for v in variants:
            metric = summary.variants[v].metrics[name]
            value = metric.value
            if value is None:
                cells.append(f"error x{metric.errors}" if metric.errors else "-")
            elif unit == "ratio":
                cells.append(f"{value:.1%}")
            else:
                cells.append(f"{value:,.2f}")
        table.add_row(name, *cells)
    labels = {"pass": "passed", "fail": "FAILED", "inconclusive": "INCONCLUSIVE"}
    gates = [
        "gates",
        *(
            labels.get(
                summary.variants[v].gates_status or "",
                "passed" if summary.variants[v].gates_passed else "FAILED",
            )
            for v in variants
        ),
    ]
    table.add_row(*gates)
    console.print(table)
    for v in variants:
        for gate in summary.variants[v].gates:
            if gate.status == "inconclusive":
                console.print(Text(f"{v} gate {gate.metric} inconclusive: {gate.reason}"))
    if summary.primary_delta is not None:
        line = (
            f"{summary.primary_metric}: {summary.candidate_variant} - "
            f"{summary.baseline_variant} = {summary.primary_delta:+.3f}"
        )
        comparison = summary.comparisons.get(summary.primary_metric)
        if comparison is not None and comparison.ci_low is not None:
            confidence = summary.confidence or 0.95
            line += (
                f"  ({confidence:.0%} interval {comparison.ci_low:+.3f} to "
                f"{comparison.ci_high:+.3f}, {comparison.method}"
            )
            if comparison.p_value is not None:
                line += f", McNemar p={comparison.p_value:.3g}"
            line += ")"
        console.print(Text(line))


@app.command("runs")
def runs_command(
    runs_dir: Annotated[Path, typer.Option(help="Trace store directory.")] = Path("runs"),
) -> None:
    """List stored runs."""

    store = _store_for(None, runs_dir)
    table = data_table(
        "Runs", ["Run", "Kind", "Experiment", "Status", "Task runs", "Started"], wide="Run"
    )
    for info in store.list_runs():
        table.add_row(
            info.run_id,
            str(info.kind),
            info.experiment,
            str(info.status),
            f"{info.metadata.get('completed_task_runs', 0)}/{info.planned_task_runs}",
            info.started_at.strftime("%Y-%m-%d %H:%M:%S"),
        )
    console.print(table)


@app.command("show-run")
def show_run_command(
    run_id: Annotated[str, typer.Argument(help="Run id from `agent-ab runs`.")],
    runs_dir: Annotated[Path, typer.Option(help="Trace store directory.")] = Path("runs"),
) -> None:
    """Print a run's summary and failed task runs."""

    from agent_ab.telemetry.store import TraceStoreError

    store = _store_for(None, runs_dir)
    try:
        info = store.get_run(run_id)
    except TraceStoreError as exc:
        failure("Run", str(exc))
        raise typer.Exit(code=1) from exc
    success("run", info.run_id, [("Experiment", info.experiment), ("Status", str(info.status))])
    _print_summary(store.get_summary(run_id))
    failed = store.list_results(run_id, success=False)
    if failed:
        table = data_table(
            "Failed task runs", ["Variant", "Task", "Rep", "Trace", "Reason"], wide="Reason"
        )
        for r in failed:
            reason = r.error or "; ".join(
                f"{v.type}({v.path}): {v.detail}" for v in r.validators if v.outcome == "fail"
            )
            table.add_row(r.variant, r.task_id, str(r.repetition), r.trace_id[:12], reason)
        console.print(table)


@app.command("reindex")
def reindex_command(
    runs_dir: Annotated[Path, typer.Option(help="Trace store directory.")] = Path("runs"),
) -> None:
    """Rebuild the SQLite index from the JSONL trace files."""

    count = _store_for(None, runs_dir).reindex()
    success("reindex", str(runs_dir), [("Traces indexed", str(count))])


@app.command("serve")
def serve_command(
    project: Annotated[
        Path, typer.Option(help="Project root holding experiments/ and prompts/.")
    ] = Path("."),
    runs_dir: Annotated[
        Path | None, typer.Option(help="Trace store directory (default: <project>/runs).")
    ] = None,
    port: Annotated[int, typer.Option(min=1, max=65535)] = 8765,
    open_browser: Annotated[
        bool, typer.Option("--open/--no-open", help="Open the GUI in a browser.")
    ] = False,
    token: Annotated[
        str | None,
        typer.Option(
            envvar="AGENT_AB_TOKEN",
            help="API access token (default: a new random one per launch).",
        ),
    ] = None,
) -> None:
    """Serve the workbench GUI and local API on http://127.0.0.1 only."""

    try:
        import uvicorn

        from agent_ab.server.app import create_app
    except ImportError as exc:
        failure("Serve", "the GUI needs extra packages: pip install -e '.[gui]'")
        raise typer.Exit(code=1) from exc

    from agent_ab.server.security import new_token

    token = token or new_token()
    from urllib.parse import quote

    url = f"http://127.0.0.1:{port}/?token={quote(token, safe='')}"
    console.print(Text(f"Agent A/B Workbench at {url}  (Ctrl+C to stop)"), soft_wrap=True)
    console.print(
        Text("Open this link once per browser; API clients send the token as X-Agent-AB-Token."),
        soft_wrap=True,
    )
    if open_browser:
        import threading
        import webbrowser

        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    app_ = create_app(project, runs_dir, token=token)
    uvicorn.run(app_, host="127.0.0.1", port=port, log_level="warning")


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
