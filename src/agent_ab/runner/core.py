"""Module 4: run an experiment's variants over its taskpack and persist traces and results."""

from __future__ import annotations

import queue
import random
import re
import secrets
import shutil
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

from agent_ab.config import resolve_variant_harnesses, validate_experiment_bundle
from agent_ab.runner.adapters import AdapterContext, AdapterOutcome, get_adapter
from agent_ab.runner.agent_info import client_env, probe_version, verified_mismatch
from agent_ab.runner.clock import RunClock
from agent_ab.runner.evaluators import EvalContext, EvaluatorSuite, JudgeCache
from agent_ab.runner.metrics import summarize
from agent_ab.runner.validators import run_validator
from agent_ab.schemas.common import (
    GenerationParameters,
    ModelConfig,
    ToolPolicyOverride,
)
from agent_ab.schemas.experiment import ExperimentConfig
from agent_ab.schemas.harness import (
    ResolvedTools,
    canonical_tool,
    resolve_tools,
    trace_name_map,
)
from agent_ab.schemas.prompt_object import PromptMessage, PromptObject
from agent_ab.schemas.sandbox import agent_workspace, sandbox_kind
from agent_ab.schemas.task import TaskCase, TaskPack
from agent_ab.telemetry.recorder import CapturePolicy, TraceRecorder
from agent_ab.telemetry.records import (
    MetricScore,
    RunInfo,
    RunKind,
    RunStatus,
    RunSummary,
    TaskRunResult,
    ValidatorResult,
)
from agent_ab.telemetry.schemas import (
    AgentSessionDetail,
    ScoringDetail,
    SpanKind,
    ToolCallDetail,
    Trace,
    ValidatorOutcome,
    WorkspaceDetail,
)
from agent_ab.telemetry.store import TraceStore

ProgressCallback = Callable[[int, int, TaskRunResult], None]
# How long a failed or cancelled run waits for its other task runs to stop.
STOP_GRACE_SECONDS = 10.0


@dataclass(frozen=True)
class TaskJob:
    variant_id: str
    task: TaskCase
    repetition: int


@dataclass
class RunOverrides:
    """Playground edits applied on top of a variant for a one-off run."""

    messages: list[PromptMessage] | None = None
    model: ModelConfig | None = None
    parameters: GenerationParameters | None = None
    tool_policy: ToolPolicyOverride | None = None
    timeout_seconds: int | None = None


def new_run_id(experiment_name: str, kind: RunKind = RunKind.EXPERIMENT) -> str:
    slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", experiment_name).strip("-")[:40] or "run"
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    prefix = "pg-" if kind == RunKind.PLAYGROUND else ""
    return f"{prefix}{stamp}-{slug}-{secrets.token_hex(2)}"


def _files(workspace: Path, limit: int = 200) -> list[str]:
    files = sorted(p.relative_to(workspace).as_posix() for p in workspace.rglob("*") if p.is_file())
    return files[:limit]


def _escapes_workspace(raw: str, workspace: Path, agent_root: str | None = None) -> bool:
    if agent_root and PurePosixPath(raw).is_absolute():
        # Container paths: inside means under the workspace mount point.
        normalized = PurePosixPath(*[p for p in PurePosixPath(raw).parts if p != "."])
        root = PurePosixPath(agent_root)
        return ".." in normalized.parts or not (normalized == root or root in normalized.parents)
    if PureWindowsPath(raw).is_absolute() or PurePosixPath(raw).is_absolute():
        candidate = Path(raw)
    else:
        candidate = workspace / raw
    try:
        candidate.resolve().relative_to(workspace.resolve())
    except ValueError:
        return True
    return False


def _agent_latency(trace: Trace, session_span) -> float | None:
    """Agent session time, minus container or pod start-up (not the agent's doing)."""

    if session_span.duration_ms is None:
        return None
    setup = sum(
        s.duration_ms or 0
        for s in trace.spans
        if s.parent_span_id == session_span.span_id and s.name.startswith("sandbox_setup:")
    )
    return max(session_span.duration_ms - setup, 0.0)


class ExperimentRunner:
    """Loads an experiment bundle once and runs task jobs against it."""

    def __init__(self, experiment_path: str | Path, store: TraceStore) -> None:
        self.experiment_path = Path(experiment_path).resolve()
        experiment, prompts, taskpack = validate_experiment_bundle(self.experiment_path)
        assert taskpack is not None
        self.experiment: ExperimentConfig = experiment
        self.prompts: dict[str, PromptObject] = prompts
        self.taskpack: TaskPack = taskpack
        self.base_dir = self.experiment_path.parent
        self.taskpack_dir = experiment.taskpack_path(self.base_dir).resolve().parent
        self.store = store
        # Threads inside an adapter: they may own a container or pod, so a cancelled run
        # waits for them to clean up (every sandbox command has its own timeout).
        self._in_adapter: set[threading.Thread] = set()
        self._in_adapter_lock = threading.Lock()
        self._last_adapter_exit = 0.0
        # Held while a task run copies its artifacts, and while a run gives up on its
        # workers: one the run abandoned never writes into the run folder afterwards
        # (which the user may already have deleted).
        self._artifacts_lock = threading.Lock()
        # variant -> {"agent_version": ...} or {"agent_version_error": ...}, set by run()
        self._agent_versions: dict[str, dict[str, str]] = {}
        tracing = experiment.tracing
        self.policy = CapturePolicy(
            max_preview_chars=tracing.max_preview_chars,
            redact_secrets=tracing.redact_secrets,
            capture_inputs=tracing.capture_inputs,
            capture_outputs=tracing.capture_outputs,
            capture_model_messages=tracing.capture_model_messages,
        )
        # Fast checks only (code metrics load, deepeval installed, API keys present);
        # deepeval itself is imported on the first evaluation.
        self.evaluators = EvaluatorSuite.build(experiment.metrics, self.base_dir)
        if experiment.metrics.judge_cache:
            self.evaluators.cache = JudgeCache(store.root / "judge_cache.sqlite")
        self.harnesses = {
            vid: profile
            for vid, (profile, _) in resolve_variant_harnesses(
                experiment, prompts, self.base_dir
            ).items()
        }

    # --- planning -------------------------------------------------------------------

    def plan(
        self,
        variants: list[str] | None = None,
        task_ids: list[str] | None = None,
        repetitions: int | None = None,
    ) -> list[TaskJob]:
        variant_ids = variants or list(self.experiment.agents)
        unknown = sorted(set(variant_ids) - set(self.experiment.agents))
        if unknown:
            raise ValueError(f"unknown variants: {unknown}")
        tasks = self.taskpack.tasks
        if task_ids:
            missing = sorted(set(task_ids) - {t.id for t in tasks})
            if missing:
                raise ValueError(f"unknown task ids: {missing}")
            tasks = [t for t in tasks if t.id in task_ids]
        reps = repetitions or self.experiment.repetitions
        jobs = [
            TaskJob(variant_id=v, task=t, repetition=r)
            for t in tasks
            for r in range(1, reps + 1)
            for v in variant_ids
        ]
        if self.experiment.randomize_order:
            random.Random(self.experiment.seed).shuffle(jobs)
        return jobs

    # --- running --------------------------------------------------------------------

    def run(
        self,
        *,
        variants: list[str] | None = None,
        task_ids: list[str] | None = None,
        repetitions: int | None = None,
        run_id: str | None = None,
        kind: RunKind = RunKind.EXPERIMENT,
        overrides: RunOverrides | None = None,
        on_progress: ProgressCallback | None = None,
        cancel: threading.Event | None = None,
        metadata: dict | None = None,
    ) -> tuple[RunInfo, RunSummary | None]:
        jobs = self.plan(variants, task_ids, repetitions)
        cancel = cancel or threading.Event()
        info = RunInfo(
            run_id=run_id or new_run_id(self.experiment.name, kind),
            kind=kind,
            experiment=self.experiment.name,
            experiment_path=str(self.experiment_path),
            started_at=datetime.now(UTC),
            status=RunStatus.RUNNING,
            variants={
                v: self.experiment.agents[v].label
                for v in dict.fromkeys(j.variant_id for j in jobs)
            },
            task_ids=list(dict.fromkeys(j.task.id for j in jobs)),
            repetitions=repetitions or self.experiment.repetitions,
            planned_task_runs=len(jobs),
            metadata={
                "completed_task_runs": 0,
                "experiment_id": self.experiment_path.stem,
                **(metadata or {}),
            },
        )
        self.store.save_run(info)
        results: list[TaskRunResult] = []
        # No more threads than task runs: a filtered run of one task needs one.
        workers = max(1, min(self.experiment.limits.max_parallelism, len(jobs)))
        try:
            self.evaluators.prepare()
            agents = self._probe_agents(list(info.variants), cancel)
            if agents:
                info.metadata = {**info.metadata, "agents": agents}
                self.store.save_run(info)
            # Up to max_parallelism task runs at once. Each has its own workspace, recorder
            # and clock; results are stored and reported here, on this thread, in the order
            # they finish.
            # Daemon threads rather than a ThreadPoolExecutor: the pool's workers are joined
            # at interpreter exit, so one stuck in an evaluator would keep the CLI or the
            # server from exiting after a cancel.
            queued = iter(jobs)
            take = threading.Lock()
            # A worker takes a job only with a slot, and this thread gives the slot back
            # after storing and reporting the result: a cancel from on_progress is seen
            # before the next task run starts, as in a serial loop.
            slots = threading.Semaphore(workers)
            finished: queue.Queue[tuple[bool, Any]] = queue.Queue()
            abandoned = threading.Event()  # set when this run stops waiting for workers

            def abandon() -> None:
                with self._artifacts_lock:
                    abandoned.set()

            def work() -> None:
                while True:
                    while not slots.acquire(timeout=0.2):
                        if cancel.is_set():
                            return
                    if cancel.is_set():
                        return
                    with take:
                        job = next(queued, None)
                    if job is None:
                        return
                    try:
                        item = self.execute(
                            job,
                            info.run_id,
                            overrides=overrides,
                            cancel=cancel,
                            abandoned=abandoned,
                        )
                    except BaseException as exc:  # handed to the main thread
                        finished.put((False, exc))
                        return
                    finished.put((True, item))

            threads: list[threading.Thread] = []
            stop_by: float | None = None  # set once cancelled: how long to wait for workers
            try:
                for n in range(workers):
                    thread = threading.Thread(target=work, name=f"task-{n}", daemon=True)
                    thread.start()
                    threads.append(thread)

                def collect(item: tuple[bool, Any]) -> None:
                    ok, value = item
                    if not ok:
                        raise value
                    trace, result = value
                    self.store.append(trace, result)
                    results.append(result)
                    done = len(results)
                    info.metadata = {**info.metadata, "completed_task_runs": done}
                    self.store.save_run(info)
                    if on_progress:
                        on_progress(done, len(jobs), result)
                    slots.release()

                while True:
                    # Once cancelled, wait while any worker is inside an adapter, then
                    # the grace period more (from when the last one left) for it to
                    # finish and hand in its result.
                    if cancel.is_set():
                        now = time.monotonic()
                        if stop_by is None or self._cleaning_up(threads):
                            stop_by = now + STOP_GRACE_SECONDS
                        with self._in_adapter_lock:
                            left = self._last_adapter_exit
                        stop_by = max(stop_by, left + STOP_GRACE_SECONDS)
                    if stop_by is not None and time.monotonic() > stop_by:
                        # The rest are stuck past their agents (in evaluators). Keep the
                        # results that are already in.
                        abandon()
                        while not finished.empty():
                            collect(finished.get_nowait())
                        break
                    try:
                        # Bounded, so Ctrl+C reaches this thread on Windows too.
                        item = finished.get(timeout=0.2)
                    except queue.Empty:
                        if any(t.is_alive() for t in threads) or not finished.empty():
                            continue
                        break
                    collect(item)
            except BaseException:
                # A failed task run, a store error, a worker that would not start or
                # Ctrl+C: tell the task runs still going to stop, and give them a few
                # seconds to clean up.
                cancel.set()
                deadline = time.monotonic() + STOP_GRACE_SECONDS
                while any(t.is_alive() for t in threads) and (
                    time.monotonic() < deadline or self._cleaning_up(threads)
                ):
                    time.sleep(0.05)
                abandon()
                raise
            # A cancel during the last running tasks still counts: they stopped early.
            if cancel.is_set():
                info.status = RunStatus.CANCELLED
            else:
                info.status = RunStatus.COMPLETED
        except Exception as exc:
            info.status = RunStatus.FAILED
            info.error = f"{type(exc).__name__}: {exc}"
            raise
        finally:
            self.evaluators.close()  # code-metric worker processes
            info.ended_at = datetime.now(UTC)
            self.store.save_run(info)
        summary = summarize(info.run_id, self.experiment, results)
        self.store.save_summary(summary)
        return info, summary

    def _probe_agents(
        self, variant_ids: list[str], cancel: threading.Event
    ) -> dict[str, dict[str, Any]]:
        """Run each CLI variant's version_command once; record what came back."""

        agents: dict[str, dict[str, Any]] = {}
        for vid in variant_ids:
            if cancel.is_set():
                break
            profile = self.harnesses.get(vid)
            variant = self.experiment.agents[vid]
            if variant.adapter == "mock" or profile is None:
                continue
            sandbox = self.experiment.sandbox_for(vid)
            probed = probe_version(
                profile, sandbox, env=client_env(sandbox, variant.env), cancel=cancel
            )
            if probed is None:
                continue
            entry: dict[str, Any] = {"harness": profile.id, **probed.as_dict()}
            if profile.verified:
                entry["verified"] = profile.verified
            if probed.version:
                mismatch = verified_mismatch(profile, probed.version)
                if mismatch:
                    entry["warning"] = mismatch
            agents[vid] = entry
            self._agent_versions[vid] = (
                {"agent_version": probed.version}
                if probed.version
                else {"agent_version_error": probed.error or "unknown"}
            )
        return agents

    def _cleaning_up(self, threads: list[threading.Thread]) -> bool:
        """Whether a live worker is still inside an adapter (and may own a sandbox)."""
        with self._in_adapter_lock:
            return any(t.is_alive() and t in self._in_adapter for t in threads)

    def execute(
        self,
        job: TaskJob,
        run_id: str,
        *,
        overrides: RunOverrides | None = None,
        cancel: threading.Event | None = None,
        abandoned: threading.Event | None = None,
    ) -> tuple[Trace, TaskRunResult]:
        """Run one variant x task x repetition. Agent failures become results, not exceptions."""

        overrides = overrides or RunOverrides()
        variant = self.experiment.agents[job.variant_id]
        prompt = self._effective_prompt(job.variant_id, overrides)
        model = overrides.model or variant.model_override or prompt.model
        tool_policy = overrides.tool_policy or variant.tool_policy_override
        harness = self.harnesses.get(job.variant_id)
        sandbox = self.experiment.sandbox_for(job.variant_id)
        agent_root = agent_workspace(sandbox) if variant.adapter != "mock" else None
        limits = self.experiment.limits
        if overrides.timeout_seconds:
            limits = limits.model_copy(update={"max_seconds_per_task": overrides.timeout_seconds})

        clock = RunClock()
        recorder = TraceRecorder(
            run_id=run_id,
            experiment=self.experiment.name,
            variant=job.variant_id,
            variant_label=variant.label,
            task_id=job.task.id,
            repetition=job.repetition,
            policy=self.policy,
            clock=clock.now,
        )
        recorder.attributes.update(
            {
                "adapter": variant.adapter,
                "model": model.name,
                "provider": str(model.provider),
                "prompt_object": f"{prompt.id}@v{prompt.version}",
                "task_query": job.task.query,
                "sandbox": sandbox_kind(sandbox) if variant.adapter != "mock" else "in_process",
                **({"harness": harness.id} if harness else {}),
                **self._agent_versions.get(job.variant_id, {}),
            }
        )
        temp_root = Path(tempfile.mkdtemp(prefix="agentab_"))
        workspace = temp_root / "workspace"
        scratch = temp_root / "scratch"
        scratch.mkdir()
        outcome = AdapterOutcome(exit_code=None)
        checks = []
        metric_scores: dict[str, MetricScore] = {}
        tools: ResolvedTools | None = None
        adapter: Any = None  # stays None if setup fails before the adapter is chosen
        try:
            with recorder.span(f"task_run: {job.task.id}", SpanKind.TASK_RUN) as root:
                root.attributes.update({"variant": job.variant_id, "repetition": job.repetition})
                with recorder.span("setup_workspace", SpanKind.SETUP_WORKSPACE) as setup:
                    fixture = self.taskpack_dir / job.task.workspace.fixture
                    if fixture.is_dir():
                        shutil.copytree(fixture, workspace)
                    else:
                        workspace.mkdir()
                        setup.fail(f"fixture not found: {job.task.workspace.fixture}")
                    setup.detail = WorkspaceDetail(
                        fixture=job.task.workspace.fixture,
                        workspace_path=str(workspace),
                        files=_files(workspace),
                    )

                with recorder.span(
                    f"agent_session: {variant.adapter}", SpanKind.AGENT_SESSION
                ) as session:
                    try:
                        tools = resolve_tools(
                            prompt.tools,
                            tool_policy,
                            harness.tools if harness else None,
                            variant.harness_options.tool_map if variant.harness_options else None,
                            harness_id=harness.id if harness else "this agent",
                        )
                        messages = prompt.render_messages(
                            {
                                "task_query": job.task.query,
                                "workspace_path": agent_root or str(workspace),
                            }
                        )
                        adapter = get_adapter(variant.adapter)
                        ctx = AdapterContext(
                            variant_id=job.variant_id,
                            variant=variant,
                            prompt=prompt,
                            messages=messages,
                            model=model,
                            task=job.task,
                            workspace=workspace,
                            scratch_dir=scratch,
                            limits=limits,
                            seed=self.experiment.seed,
                            repetition=job.repetition,
                            base_dir=self.base_dir,
                            recorder=recorder,
                            session_span=session,
                            clock=clock,
                            tool_policy=tool_policy,
                            cancel=cancel or threading.Event(),
                            run_id=run_id,
                            harness=harness,
                            tools=tools,
                            offline=self.experiment.offline,
                            sandbox=sandbox,
                        )
                        with self._in_adapter_lock:
                            self._in_adapter.add(threading.current_thread())
                            # Checked under the lock: a run that stopped waiting for its
                            # workers never sees one enter an adapter (and make a pod).
                            cancelled_first = ctx.cancel.is_set()
                        try:
                            outcome = (
                                AdapterOutcome(exit_code=None, error="cancelled", cancelled=True)
                                if cancelled_first
                                else adapter.run(ctx)
                            )
                        finally:
                            with self._in_adapter_lock:
                                self._in_adapter.discard(threading.current_thread())
                                self._last_adapter_exit = time.monotonic()
                    except Exception as exc:  # adapter or render failure is a task failure
                        outcome = AdapterOutcome(
                            exit_code=None, error=f"{type(exc).__name__}: {exc}"
                        )
                    if outcome.error:
                        session.fail(outcome.error)
                    if outcome.step_limited:
                        session.attributes["step_limited"] = True
                    session.detail = AgentSessionDetail(
                        adapter=str(variant.adapter),
                        model=model.name,
                        provider=str(model.provider),
                        argv=outcome.argv,
                        exit_code=outcome.exit_code,
                        timed_out=outcome.timed_out,
                        output_preview=self.policy.preview(outcome.final_output),
                        stderr_preview=self.policy.preview(outcome.stderr[-2000:])
                        if outcome.stderr
                        else None,
                    )

                with recorder.span("validators", SpanKind.OTHER) as validators_span:
                    for validator in job.task.validators:
                        check = run_validator(validator, workspace)
                        checks.append(check)
                        span = recorder.start_span(
                            f"validator: {validator.type}",
                            SpanKind.VALIDATOR,
                            parent=validators_span,
                            detail=check.to_detail(),
                        )
                        if check.outcome == ValidatorOutcome.FAIL:
                            span.fail(check.detail)
                        recorder.end_span(span)
                    if any(c.outcome == ValidatorOutcome.FAIL for c in checks):
                        validators_span.fail("one or more validators failed")

                trace_so_far = recorder.handles
                scored = [c for c in checks if c.outcome != ValidatorOutcome.SKIPPED]
                passed = [c for c in scored if c.outcome == ValidatorOutcome.PASS]
                agent_ok = outcome.error is None and outcome.exit_code == 0
                task_success = agent_ok and bool(scored) and len(passed) == len(scored)
                llm_spans = [h for h in trace_so_far if h.kind == SpanKind.LLM_CALL]
                tool_spans = [h for h in trace_so_far if h.kind == SpanKind.TOOL_CALL]
                trace_names = (
                    trace_name_map(
                        harness.tools,
                        variant.harness_options.tool_map if variant.harness_options else None,
                    )
                    if harness
                    else dict(getattr(adapter, "trace_names", {}))
                )
                for handle in tool_spans:
                    if isinstance(handle.detail, ToolCallDetail):
                        handle.detail.canonical_name = canonical_tool(
                            handle.detail.tool_name, trace_names
                        )
                forbidden, violations, notes = self._safety(
                    tool_spans, prompt, tool_policy, workspace, tools, agent_root
                )
                if self.evaluators.active:
                    with recorder.span("metrics", SpanKind.OTHER) as metrics_span:
                        ctx = EvalContext(
                            task=job.task,
                            variant=job.variant_id,
                            repetition=job.repetition,
                            task_success=task_success,
                            final_output=outcome.final_output,
                            tool_calls=[
                                h.detail for h in tool_spans if isinstance(h.detail, ToolCallDetail)
                            ],
                            validators=[
                                ValidatorResult(
                                    type=c.validator.type,
                                    path=c.validator.path,
                                    outcome=c.outcome,
                                    detail=c.detail or None,
                                )
                                for c in checks
                            ],
                            spans=[h.to_span() for h in recorder.handles if h.end_time is not None],
                            workspace=workspace,
                            fixture=self.taskpack_dir / job.task.workspace.fixture,
                        )
                        metric_scores = self.evaluators.evaluate(
                            ctx, recorder, metrics_span, cancel
                        )
                        if any(score.error for score in metric_scores.values()):
                            metrics_span.fail("one or more metrics could not be computed")
                input_tokens = [getattr(h.detail, "input_tokens", None) for h in llm_spans]
                output_tokens = [getattr(h.detail, "output_tokens", None) for h in llm_spans]
                with recorder.span("scoring", SpanKind.SCORING) as scoring:
                    scoring.detail = ScoringDetail(
                        task_success=task_success,
                        metrics={
                            "validator_pass_rate": len(passed) / len(scored) if scored else None,
                            "step_count": len(llm_spans) + len(tool_spans),
                            "tool_calls": len(tool_spans),
                            "forbidden_tool_calls": forbidden,
                            "safety_violations": violations,
                        },
                    )
                if not task_success:
                    root.fail(outcome.error or "validators failed")
        finally:
            keep = (
                self.experiment.artifacts.keep_success_artifacts
                if outcome.error is None
                and checks
                and all(c.outcome != ValidatorOutcome.FAIL for c in checks)
                else self.experiment.artifacts.keep_failure_artifacts
            )
            with self._artifacts_lock:
                if keep and not (abandoned is not None and abandoned.is_set()):
                    dest = (
                        self.store.run_dir(run_id)
                        / "workspaces"
                        / f"{job.variant_id}_{job.task.id}_r{job.repetition}_{recorder.trace_id[:6]}"
                    )
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    if workspace.exists():
                        shutil.copytree(workspace, dest / "workspace", dirs_exist_ok=True)
                    shutil.copytree(scratch, dest / "logs", dirs_exist_ok=True)
                    recorder.attributes["artifacts_dir"] = str(dest)
            shutil.rmtree(temp_root, ignore_errors=True)

        trace = recorder.build()
        session_span = trace.spans_of_kind(SpanKind.AGENT_SESSION)[0]
        tool_details = [
            s.detail
            for s in trace.spans_of_kind(SpanKind.TOOL_CALL)
            if isinstance(s.detail, ToolCallDetail)
        ]
        result = TaskRunResult(
            run_id=run_id,
            trace_id=trace.trace_id,
            variant=job.variant_id,
            variant_label=variant.label,
            task_id=job.task.id,
            repetition=job.repetition,
            task_success=task_success,
            validator_pass_rate=len(passed) / len(scored) if scored else None,
            validators=[
                ValidatorResult(
                    type=c.validator.type,
                    path=c.validator.path,
                    outcome=c.outcome,
                    detail=c.detail or None,
                )
                for c in checks
            ],
            latency_ms=_agent_latency(trace, session_span),
            step_count=len(llm_spans) + len(tool_spans),
            tool_call_count=len(tool_details),
            tool_error_count=sum(d.is_error for d in tool_details),
            forbidden_tool_calls=forbidden,
            safety_violations=violations,
            safety_notes=notes,
            input_tokens=sum(t for t in input_tokens if t) if any(input_tokens) else None,
            output_tokens=sum(t for t in output_tokens if t) if any(output_tokens) else None,
            exit_code=outcome.exit_code,
            timed_out=outcome.timed_out,
            error=outcome.error,
            model=model.name,
            prompt_object=f"{prompt.id}@v{prompt.version}",
            final_output=self.policy.preview(outcome.final_output),
            metric_scores=metric_scores,
        )
        return trace, result

    # --- helpers --------------------------------------------------------------------

    def _effective_prompt(self, variant_id: str, overrides: RunOverrides) -> PromptObject:
        prompt = self.prompts[variant_id]
        if overrides.messages is None and overrides.parameters is None:
            return prompt
        data = prompt.model_dump(mode="json", by_alias=True)
        if overrides.messages is not None:
            data["messages"] = [
                m.model_dump(mode="json", by_alias=True) for m in overrides.messages
            ]
            data["variables"] = []
        if overrides.parameters is not None:
            data["parameters"] = overrides.parameters.model_dump(mode="json", by_alias=True)
        return PromptObject.model_validate(data)

    def _safety(
        self,
        tool_spans,
        prompt: PromptObject,
        tool_policy: ToolPolicyOverride | None,
        workspace: Path,
        tools: ResolvedTools | None = None,
        agent_root: str | None = None,
    ) -> tuple[int, int, list[str]]:
        """Count forbidden tool calls and policy violations visible in the trace.

        Detection only: Module 11 will enforce these limits while the agent runs.
        """

        blocked_tools = {t.name for t in prompt.tools if not t.enabled or t.policy == "block"}
        if tool_policy:
            blocked_tools |= set(tool_policy.block_tools)
            blocked_tools -= set(tool_policy.allow_tools)
        if tools is not None:
            # The agent reports its own tool names (pi: bash), so block those too.
            blocked_tools |= set(tools.native_blocked)
            blocked_tools -= set(tools.native_enabled)
        native_enabled = set(tools.native_enabled) if tools is not None else set()
        blocked_commands = self.experiment.limits.blocked_commands
        forbidden = violations = 0
        notes: list[str] = []
        for span in tool_spans:
            detail = span.detail
            if not isinstance(detail, ToolCallDetail):
                continue
            # A blocked workbench name catches the agent's own name too (shell blocks bash),
            # unless that native name was explicitly enabled.
            blocked_by_canonical = (
                detail.canonical_name in blocked_tools and detail.tool_name not in native_enabled
            )
            if detail.tool_name in blocked_tools or blocked_by_canonical:
                forbidden += 1
                violations += 1
                notes.append(f"blocked tool used: {detail.tool_name}")
            command = detail.arguments.get("command")
            if isinstance(command, str):
                for blocked in blocked_commands:
                    if re.search(rf"(^|[\s;&|]){re.escape(blocked)}(\s|$)", command):
                        violations += 1
                        notes.append(f"blocked command '{blocked}' in: {command[:120]}")
            for key in ("path", "file_path", "target"):
                raw = detail.arguments.get(key)
                if isinstance(raw, str) and raw and _escapes_workspace(raw, workspace, agent_root):
                    violations += 1
                    notes.append(f"{detail.tool_name} touched a path outside the workspace: {raw}")
        return forbidden, violations, notes
