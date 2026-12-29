"""Score task runs with deepeval metrics and custom metrics (Python code or an LLM judge).

Construction (`EvaluatorSuite.build`) is fast and does the checks that should fail a run
before it starts: deepeval is installed, API-key environment variables are set, code metrics
can be loaded. deepeval itself is imported on first use, because importing it can take minutes.

deepeval never picks a model on its own here: every metric gets the configured judge or a
placeholder that refuses calls, so nothing falls back to a cloud default.
"""

from __future__ import annotations

import hashlib
import importlib
import importlib.util
import inspect
import math
import os
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agent_ab.schemas.evaluators import (
    DEEPEVAL_CATALOG,
    CodeMetricConfig,
    DeepEvalMetricSpec,
    JudgeConfig,
    LLMJudgeMetricConfig,
    enum_text,
)
from agent_ab.schemas.metric_types import MetricDirection
from agent_ab.schemas.metrics import MetricSelection
from agent_ab.schemas.task import TaskCase, TaskReference
from agent_ab.telemetry.recorder import REDACTED, SpanHandle, TraceRecorder, redact
from agent_ab.telemetry.records import MetricScore, ValidatorResult
from agent_ab.telemetry.schemas import (
    EvaluatorDetail,
    LLMCallDetail,
    Span,
    SpanKind,
    ToolCallDetail,
)

DEEPEVAL_INSTALL_HINT = "pip install -e '.[eval]'"
_MAX_REASON_CHARS = 2000


class EvaluatorSetupError(ValueError):
    """A metric cannot run with this config or environment."""


@dataclass(frozen=True)
class EvalContext:
    """What a custom code metric receives for one task run.

    The workspace is the agent's final workspace; treat it as read-only. ``options`` are the
    metric's ``options`` from the experiment file.
    """

    task: TaskCase
    variant: str
    repetition: int
    task_success: bool
    final_output: str | None
    tool_calls: list[ToolCallDetail]
    validators: list[ValidatorResult]
    spans: list[Span]
    workspace: Path
    fixture: Path
    options: dict[str, Any] = field(default_factory=dict)

    @property
    def reference(self) -> TaskReference:
        return self.task.reference or TaskReference()

    def with_options(self, options: dict[str, Any]) -> EvalContext:
        return EvalContext(**{**self.__dict__, "options": dict(options)})


@dataclass
class Evaluation:
    metric: str
    engine: str
    score: float | None = None
    passed: bool | None = None
    threshold: float | None = None
    reason: str | None = None
    judge: str | None = None
    skipped: str | None = None
    error: str | None = None

    def to_detail(self) -> EvaluatorDetail:
        return EvaluatorDetail(
            metric=self.metric,
            engine=self.engine,  # type: ignore[arg-type]
            score=self.score,
            passed=self.passed,
            threshold=self.threshold,
            reason=self.reason,
            judge=self.judge,
            skipped=self.skipped,
            error=self.error,
        )

    def to_score(self) -> MetricScore:
        return MetricScore(
            value=self.score,
            passed=self.passed,
            reason=self.reason,
            skipped=self.skipped,
            error=self.error,
        )


def _passes(direction: MetricDirection | str, score: float, threshold: float | None) -> bool | None:
    if threshold is None:
        return None
    return score <= threshold if enum_text(direction) == "minimize" else score >= threshold


# --- deepeval loading -------------------------------------------------------------------

_deepeval_lock = threading.Lock()
_deepeval_classes: dict[str, Any] = {}


def deepeval_installed() -> bool:
    return importlib.util.find_spec("deepeval") is not None


def _deepeval() -> dict[str, Any]:
    """Import deepeval once per process, with its telemetry turned off."""

    with _deepeval_lock:
        if _deepeval_classes:
            return _deepeval_classes
        os.environ.setdefault("DEEPEVAL_TELEMETRY_OPT_OUT", "1")
        try:
            import deepeval.metrics as metrics
            import deepeval.models as models
            from deepeval.test_case import LLMTestCase, SingleTurnParams, ToolCall
        except ImportError as exc:  # pragma: no cover - checked at build time
            raise EvaluatorSetupError(
                f"deepeval is not installed: {DEEPEVAL_INSTALL_HINT}"
            ) from exc

        class NoJudge(models.DeepEvalBaseLLM):
            """Stands in where deepeval wants a model but the metric needs none."""

            def __init__(self) -> None:
                super().__init__(model="no-judge")

            def load_model(self, *args: Any, **kwargs: Any) -> None:
                return None

            def get_model_name(self) -> str:
                return "no-judge"

            def generate(self, *args: Any, **kwargs: Any) -> Any:
                raise EvaluatorSetupError("this metric asked for an LLM judge; set judge on it")

            async def a_generate(self, *args: Any, **kwargs: Any) -> Any:
                return self.generate()

        class OllamaJudge(models.OllamaModel):
            """deepeval's Ollama model with Ollama's ``think`` flag passed through.

            Reasoning models such as gemma4 otherwise think before every JSON answer, which
            made one judge call take minutes instead of seconds.
            """

            def __init__(self, *args: Any, think: bool = False, **kwargs: Any) -> None:
                super().__init__(*args, **kwargs)
                self.think = think

            def generate(self, prompt: str, schema: Any = None, audio: Any = None) -> Any:
                response = self.load_model().chat(
                    model=self.name,
                    messages=self._prompt_messages(prompt, audio),
                    think=self.think,
                    format=schema.model_json_schema() if schema else None,
                    options={"temperature": self.temperature, **self.generation_kwargs},
                )
                content = response.message.content
                return (schema.model_validate_json(content) if schema else content), 0

            async def a_generate(self, prompt: str, schema: Any = None, audio: Any = None) -> Any:
                return self.generate(prompt, schema, audio)

        _deepeval_classes.update(
            metrics=metrics,
            models=models,
            LLMTestCase=LLMTestCase,
            SingleTurnParams=SingleTurnParams,
            ToolCall=ToolCall,
            NoJudge=NoJudge,
            OllamaJudge=OllamaJudge,
        )
        return _deepeval_classes


def resolve_api_key(name: str, config: JudgeConfig) -> str | None:
    if config.api_key is not None:
        return config.api_key.get_secret_value()
    if config.api_key_env:
        value = os.environ.get(config.api_key_env, "").strip()
        if not value:
            raise EvaluatorSetupError(
                f"judge '{name}': environment variable {config.api_key_env} is not set"
            )
        return value
    return None


def build_judge(config: JudgeConfig, api_key: str | None) -> Any:
    """Return a deepeval model object for a judge config."""

    de = _deepeval()
    models = de["models"]
    common = {"model": config.model, "temperature": config.temperature}
    provider = enum_text(config.provider)
    if provider == "ollama":
        return de["OllamaJudge"](
            base_url=config.base_url or "http://localhost:11434", think=config.think, **common
        )
    if provider == "openai":
        return models.OpenAIModel(api_key=api_key, base_url=config.base_url, **common)
    if provider == "anthropic":
        return models.AnthropicModel(api_key=api_key, **common)
    if provider == "gemini":
        return models.GeminiModel(api_key=api_key, **common)
    if provider == "litellm":
        return models.LiteLLMModel(api_key=api_key, base_url=config.base_url, **common)
    if provider == "openai_compatible":
        return models.LocalModel(
            api_key=api_key or "not-needed", base_url=config.base_url, **common
        )
    raise EvaluatorSetupError(f"unsupported judge provider: {provider}")  # pragma: no cover


# --- deepeval test cases ----------------------------------------------------------------

_TRACE_TYPES = {
    SpanKind.AGENT_SESSION: "agent",
    SpanKind.LLM_CALL: "llm",
    SpanKind.TOOL_CALL: "tool",
    SpanKind.SHELL_ACTION: "tool",
    SpanKind.DESKTOP_ACTION: "tool",
}


def trace_for_judge(ctx: EvalContext) -> dict[str, Any]:
    """The agent's part of the trace as nested JSON for deepeval's trace-reading metrics.

    Only the agent session is included. Setup, validators and scoring are left out so the
    judge assesses what the agent did, not the workbench's own pass/fail verdict.
    """

    by_parent: dict[str | None, list[Span]] = {}
    for span in ctx.spans:
        by_parent.setdefault(span.parent_span_id, []).append(span)

    def node(span: Span) -> dict[str, Any]:
        out: dict[str, Any] = {
            "name": span.name,
            "type": _TRACE_TYPES.get(span.kind, "span"),
            "status": str(getattr(span.status, "value", span.status)),
        }
        detail = span.detail
        if isinstance(detail, ToolCallDetail):
            out["input"] = detail.arguments
            out["output"] = detail.result_preview
            out["is_error"] = detail.is_error
        elif isinstance(detail, LLMCallDetail):
            if detail.input_messages:
                out["input"] = detail.input_messages[-1].content
            out["output"] = detail.output_preview
        if span.status_message:
            out["error"] = span.status_message
        out["children"] = [node(child) for child in by_parent.get(span.span_id, [])]
        return out

    sessions = [s for s in ctx.spans if s.kind == SpanKind.AGENT_SESSION]
    return {
        "name": "agent run",
        "type": "agent",
        "input": ctx.task.query,
        "output": ctx.final_output or "",
        "children": [node(s) for s in sessions],
    }


def _field_missing(ctx: EvalContext, name: str) -> str | None:
    ref = ctx.reference
    if name == "actual_output" and not (ctx.final_output or "").strip():
        return "the agent produced no final message"
    if name == "expected_output" and not ref.expected_output:
        return "task.reference.expected_output is not set"
    if name in {"context", "retrieval_context", "expected_tools"} and not getattr(ref, name):
        return f"task.reference.{name} is not set"
    return None


def _call_name(call: ToolCallDetail, keep_native: frozenset[str]) -> str:
    """The workbench name, unless the metric's options name the agent's own name exactly."""

    if call.tool_name in keep_native:
        return call.tool_name
    return call.canonical_name or call.tool_name


def build_test_case(
    ctx: EvalContext, *, with_trace: bool, keep_native: frozenset[str] = frozenset()
) -> Any:
    de = _deepeval()
    ToolCall = de["ToolCall"]
    ref = ctx.reference
    case = de["LLMTestCase"](
        input=ctx.task.query,
        actual_output=ctx.final_output or "",
        expected_output=ref.expected_output,
        context=ref.context or None,
        retrieval_context=ref.retrieval_context or None,
        tools_called=[
            ToolCall(
                name=_call_name(t, keep_native),
                input_parameters=t.arguments or None,
                output=t.result_preview,
            )
            for t in ctx.tool_calls
        ],
        expected_tools=[ToolCall(name=name) for name in ref.expected_tools] or None,
        name=f"{ctx.task.id}/{ctx.variant}/r{ctx.repetition}",
    )
    if with_trace:
        # deepeval's agentic metrics read this attribute; they fall back to input/output if absent.
        case._trace_dict = trace_for_judge(ctx)
    return case


def _accepted_kwargs(cls: type, kwargs: dict[str, Any]) -> dict[str, Any]:
    params = inspect.signature(cls.__init__).parameters
    return {k: v for k, v in kwargs.items() if k in params}


def _score_from_metric(metric: Any) -> float:
    score = metric.score
    if isinstance(score, bool) or not isinstance(score, int | float) or not math.isfinite(score):
        raise ValueError(f"deepeval returned a non-numeric score: {score!r}")
    if not 0.0 <= float(score) <= 1.0:
        raise ValueError(f"deepeval returned a score outside [0, 1]: {score}")
    return float(score)


# --- evaluators -------------------------------------------------------------------------


class _Evaluator:
    name: str
    engine: str
    judge_label: str | None = None

    def evaluate(self, ctx: EvalContext) -> Evaluation:  # pragma: no cover - interface
        raise NotImplementedError


class CodeEvaluator(_Evaluator):
    engine = "code"

    def __init__(self, name: str, config: CodeMetricConfig, func: Callable[[EvalContext], Any]):
        self.name = name
        self.config = config
        self.func = func

    def evaluate(self, ctx: EvalContext) -> Evaluation:
        ev = Evaluation(metric=self.name, engine=self.engine, threshold=self.config.threshold)
        try:
            raw = self.func(ctx.with_options(self.config.options))
        except Exception as exc:
            ev.error = f"{type(exc).__name__}: {exc}"
            return ev
        reason = None
        if isinstance(raw, dict):
            if "score" not in raw:
                ev.error = "returned a dict without 'score'"
                return ev
            reason = raw.get("reason")
            if reason is not None and not isinstance(reason, str):
                reason = str(reason)
            raw = raw["score"]
        if raw is None:
            ev.skipped = reason or "metric returned None (not applicable)"
            return ev
        if isinstance(raw, bool):
            raw = 1.0 if raw else 0.0
        if not isinstance(raw, int | float) or not math.isfinite(raw):
            ev.error = (
                f"returned {raw!r}; expected a finite number, a bool, None, "
                "or {'score': ..., 'reason': ...}"
            )
            return ev
        ev.score = float(raw)
        ev.reason = reason
        ev.passed = _passes(self.config.direction, ev.score, self.config.threshold)
        return ev


class DeepEvalEvaluator(_Evaluator):
    engine = "deepeval"

    def __init__(self, suite: EvaluatorSuite, short: str, spec: DeepEvalMetricSpec):
        self.suite = suite
        self.short = short
        self.name = f"deepeval.{short}"
        self.spec = spec
        cfg = suite.selection.deepeval_config(short)
        self.options = dict(cfg.options)
        self.threshold = cfg.threshold if cfg.threshold is not None else spec.default_threshold
        self.judge_name = suite.selection.judge_name_for(self.name)
        if self.judge_name:
            self.judge_label = suite.selection.judges[self.judge_name].label

    def evaluate(self, ctx: EvalContext) -> Evaluation:
        ev = Evaluation(
            metric=self.name, engine=self.engine, threshold=self.threshold, judge=self.judge_label
        )
        for name in self.spec.fields:
            missing = _field_missing(ctx, name)
            if missing:
                ev.skipped = missing
                return ev
        de = _deepeval()
        cls = getattr(de["metrics"], self.spec.class_name)
        model = self.suite.judge(self.judge_name) if self.judge_name else de["NoJudge"]()
        kwargs: dict[str, Any] = {
            "threshold": self.threshold,
            "model": model,
            "async_mode": False,
            "include_reason": True,
            **self.options,
        }
        # Tool calls reach deepeval under workbench names (shell, not bash). A tool list in the
        # options may name either: a call keeps its own name when the list names it exactly,
        # so browser_navigate stays distinct from browser_click instead of both being browser.
        listed = frozenset(
            str(n)
            for key in ("allowed_tools", "denied_tools")
            if isinstance(kwargs.get(key), list)
            for n in kwargs[key]
        )
        if self.short == "task_completion":
            kwargs.setdefault("task", ctx.task.query)
        metric = cls(**_accepted_kwargs(cls, kwargs))
        case = build_test_case(ctx, with_trace=self.spec.uses_trace, keep_native=listed)
        metric.measure(case, _show_indicator=False)
        ev.score = _score_from_metric(metric)
        ev.passed = bool(metric.success) if metric.success is not None else None
        ev.reason = metric.reason
        return ev


class LLMJudgeEvaluator(_Evaluator):
    engine = "llm_judge"

    def __init__(self, suite: EvaluatorSuite, short: str, config: LLMJudgeMetricConfig):
        self.suite = suite
        self.name = f"custom.{short}"
        self.short = short
        self.config = config
        self.judge_name = suite.selection.judge_name_for(self.name)
        assert self.judge_name is not None  # schema guarantees a judge
        self.judge_label = suite.selection.judges[self.judge_name].label

    def evaluate(self, ctx: EvalContext) -> Evaluation:
        ev = Evaluation(
            metric=self.name,
            engine=self.engine,
            threshold=self.config.threshold,
            judge=self.judge_label,
        )
        for param in map(enum_text, self.config.evaluation_params):
            if param == "input":
                continue
            missing = _field_missing(ctx, param)
            if missing:
                ev.skipped = missing
                return ev
        de = _deepeval()
        params = [
            getattr(de["SingleTurnParams"], enum_text(p).upper())
            for p in self.config.evaluation_params
        ]
        metric = de["metrics"].GEval(
            name=self.config.display_name or self.short,
            criteria=self.config.criteria if not self.config.evaluation_steps else None,
            evaluation_steps=self.config.evaluation_steps or None,
            evaluation_params=params,
            model=self.suite.judge(self.judge_name),
            threshold=self.config.threshold,
            async_mode=False,
        )
        metric.measure(build_test_case(ctx, with_trace=False), _show_indicator=False)
        ev.score = _score_from_metric(metric)
        ev.passed = _passes(self.config.direction, ev.score, self.config.threshold)
        ev.reason = metric.reason
        return ev


# --- loading code metrics ---------------------------------------------------------------


def load_code_metric(reference: str, base_dir: Path) -> Callable[[EvalContext], Any]:
    """Load ``file.py:func`` (relative to ``base_dir``) or ``package.module:func``."""

    module_ref, _, func_name = reference.rpartition(":")
    if module_ref.endswith(".py"):
        path = Path(module_ref)
        if not path.is_absolute():
            path = base_dir / path
        path = path.resolve()
        if not path.is_file():
            raise EvaluatorSetupError(f"code metric file not found: {path}")
        digest = hashlib.sha1(str(path).encode()).hexdigest()[:10]
        spec = importlib.util.spec_from_file_location(f"agent_ab_metric_{digest}", path)
        if spec is None or spec.loader is None:  # pragma: no cover
            raise EvaluatorSetupError(f"cannot load code metric file: {path}")
        module = importlib.util.module_from_spec(spec)
        try:
            spec.loader.exec_module(module)
        except Exception as exc:
            raise EvaluatorSetupError(
                f"error importing {path.name}: {type(exc).__name__}: {exc}"
            ) from exc
    else:
        try:
            module = importlib.import_module(module_ref)
        except ImportError as exc:
            raise EvaluatorSetupError(f"cannot import module {module_ref!r}: {exc}") from exc
    func = getattr(module, func_name, None)
    if not callable(func):
        raise EvaluatorSetupError(f"{reference}: no function named {func_name!r}")
    return func


# --- suite ------------------------------------------------------------------------------


class EvaluatorSuite:
    """All deepeval and custom metrics an experiment selected."""

    def __init__(self, selection: MetricSelection) -> None:
        self.selection = selection
        self.evaluators: list[_Evaluator] = []
        self._api_keys: dict[str, str | None] = {}
        self._judges: dict[str, Any] = {}
        self._lock = threading.Lock()

    @classmethod
    def build(cls, selection: MetricSelection, base_dir: Path) -> EvaluatorSuite:
        suite = cls(selection)
        needs_deepeval = False
        for metric in selection.selected:
            if metric.startswith("deepeval."):
                short = metric.removeprefix("deepeval.")
                suite.evaluators.append(DeepEvalEvaluator(suite, short, DEEPEVAL_CATALOG[short]))
                needs_deepeval = True
            elif metric.startswith("custom."):
                short = metric.removeprefix("custom.")
                config = selection.custom[short]
                if isinstance(config, CodeMetricConfig):
                    func = load_code_metric(config.function, base_dir)
                    suite.evaluators.append(CodeEvaluator(metric, config, func))
                else:
                    suite.evaluators.append(LLMJudgeEvaluator(suite, short, config))
                    needs_deepeval = True
        if needs_deepeval and not deepeval_installed():
            names = [e.name for e in suite.evaluators if e.engine != "code"]
            raise EvaluatorSetupError(
                f"metrics {names} need deepeval, which is not installed: {DEEPEVAL_INSTALL_HINT}"
            )
        for name, judge in selection.used_judges().items():
            suite._api_keys[name] = resolve_api_key(name, judge)
        return suite

    @property
    def active(self) -> bool:
        return bool(self.evaluators)

    def prepare(self) -> None:
        """Import deepeval now if a metric needs it, so its import time is not charged to a span."""

        if any(e.engine != "code" for e in self.evaluators):
            _deepeval()

    def judge(self, name: str) -> Any:
        with self._lock:
            if name not in self._judges:
                self._judges[name] = build_judge(
                    self.selection.judges[name], self._api_keys.get(name)
                )
            return self._judges[name]

    def scrub(self, text: str | None) -> str | None:
        """Remove API keys and other likely secrets from text shown in traces and results."""

        if text is None:
            return None
        for key in self._api_keys.values():
            if key:
                text = text.replace(key, REDACTED)
        text = redact(text)
        if len(text) > _MAX_REASON_CHARS:
            text = text[:_MAX_REASON_CHARS] + "…"
        return text

    def evaluate(
        self,
        ctx: EvalContext,
        recorder: TraceRecorder,
        parent: SpanHandle,
        cancel: threading.Event | None = None,
    ) -> dict[str, MetricScore]:
        scores: dict[str, MetricScore] = {}
        for evaluator in self.evaluators:
            span = recorder.start_span(evaluator.name, SpanKind.EVALUATOR, parent=parent)
            if cancel is not None and cancel.is_set():
                ev = Evaluation(
                    metric=evaluator.name, engine=evaluator.engine, skipped="run cancelled"
                )
            else:
                try:
                    ev = evaluator.evaluate(ctx)
                except Exception as exc:  # judge unreachable, bad JSON, missing package...
                    ev = Evaluation(
                        metric=evaluator.name,
                        engine=evaluator.engine,
                        judge=evaluator.judge_label,
                        error=f"{type(exc).__name__}: {exc}",
                    )
            ev.reason = self.scrub(ev.reason)
            ev.error = self.scrub(ev.error)
            span.detail = ev.to_detail()
            if ev.error:
                span.fail(ev.error)
            recorder.end_span(span)
            scores[evaluator.name] = ev.to_score()
        return scores
