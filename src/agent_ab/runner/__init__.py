"""Module 4: runner core, adapters, validator executor, and metrics."""

from agent_ab.runner.core import ExperimentRunner, RunOverrides, TaskJob, new_run_id
from agent_ab.runner.evaluators import EvalContext, EvaluatorSetupError, EvaluatorSuite
from agent_ab.runner.metrics import COMPUTED_METRICS, summarize, variant_metrics
from agent_ab.runner.validators import run_validator

__all__ = [
    "COMPUTED_METRICS",
    "EvalContext",
    "EvaluatorSetupError",
    "EvaluatorSuite",
    "ExperimentRunner",
    "RunOverrides",
    "TaskJob",
    "new_run_id",
    "run_validator",
    "summarize",
    "variant_metrics",
]
