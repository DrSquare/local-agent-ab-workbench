"""Regression tests for issues found in the Module 1-2 review, plus CLI output tests."""

from __future__ import annotations

import math
from pathlib import Path

import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from agent_ab.cli import app
from agent_ab.config import load_experiment, load_prompt_object, load_taskpack
from agent_ab.schemas.metrics import MetricSelection
from agent_ab.schemas.prompt_object import PromptObject
from agent_ab.schemas.task import TaskValidator
from agent_ab.yaml_io import YamlConfigError, load_yaml_mapping

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEMO_EXPERIMENT = PROJECT_ROOT / "experiments" / "demo_openclaw_prompt_ab.yaml"
DEMO_PROMPT = PROJECT_ROOT / "prompts" / "baseline_openclaw.yaml"
DEMO_TASKPACK = PROJECT_ROOT / "taskpacks" / "desktop_basics" / "tasks.yaml"


def _prompt_payload(**overrides: object) -> dict:
    payload: dict = {
        "id": "static_prompt",
        "version": 1,
        "messages": [{"role": "user", "content": "List the files in the workspace."}],
        "model": {"provider": "ollama", "name": "llama3.1:8b"},
    }
    payload.update(overrides)
    return payload


# --- prompt objects -------------------------------------------------------------------


@pytest.mark.parametrize("variables", [None, []])
def test_prompt_without_template_variables_validates(variables: list[str] | None) -> None:
    payload = _prompt_payload() if variables is None else _prompt_payload(variables=variables)

    prompt = PromptObject.model_validate(payload)

    assert prompt.variables == []
    assert prompt.render_messages({})[0].content == "List the files in the workspace."


def test_prompt_requires_a_user_message() -> None:
    payload = _prompt_payload(messages=[{"role": "system", "content": "Be careful."}])

    with pytest.raises(ValidationError, match="at least one user message"):
        PromptObject.model_validate(payload)


def test_prompt_rejects_undeclared_template_variables() -> None:
    payload = _prompt_payload(
        messages=[{"role": "user", "content": "Do {task_query} in {workspace_path}"}],
        variables=["task_query"],
    )

    with pytest.raises(ValidationError, match="not declared"):
        PromptObject.model_validate(payload)


# --- YAML round trip ------------------------------------------------------------------


def test_yaml_round_trip_keeps_explicit_nulls(tmp_path: Path) -> None:
    experiment = load_experiment(DEMO_EXPERIMENT).model_copy(update={"seed": None})
    out = tmp_path / "experiment.yaml"

    experiment.to_yaml_file(out)

    assert load_experiment(out).seed is None


@pytest.mark.parametrize(
    ("loader", "source"),
    [
        (load_experiment, DEMO_EXPERIMENT),
        (load_prompt_object, DEMO_PROMPT),
        (load_taskpack, DEMO_TASKPACK),
    ],
)
def test_yaml_round_trip_is_lossless(loader, source: Path, tmp_path: Path) -> None:
    original = loader(source)
    out = tmp_path / "copy.yaml"

    original.to_yaml_file(out)

    assert loader(out) == original


# --- YAML loader hardening --------------------------------------------------------------


def test_yaml_loader_rejects_directory(tmp_path: Path) -> None:
    with pytest.raises(YamlConfigError, match="not a file"):
        load_yaml_mapping(tmp_path)


def test_yaml_loader_rejects_non_utf8_file(tmp_path: Path) -> None:
    path = tmp_path / "utf16.yaml"
    path.write_text("id: x\n", encoding="utf-16")

    with pytest.raises(YamlConfigError, match="not UTF-8"):
        load_yaml_mapping(path)


def test_yaml_loader_rejects_unhashable_key(tmp_path: Path) -> None:
    path = tmp_path / "complex_key.yaml"
    path.write_text("? [a, b]\n: 1\n", encoding="utf-8")

    with pytest.raises(YamlConfigError, match="unsupported YAML key"):
        load_yaml_mapping(path)


@pytest.mark.parametrize(("text", "message"), [("", "empty"), ("- a\n- b\n", "mapping")])
def test_yaml_loader_rejects_empty_or_non_mapping(tmp_path: Path, text: str, message: str) -> None:
    path = tmp_path / "bad.yaml"
    path.write_text(text, encoding="utf-8")

    with pytest.raises(YamlConfigError, match=message):
        load_yaml_mapping(path)


# --- task validators --------------------------------------------------------------------


@pytest.mark.parametrize(
    "payload",
    [
        {"type": "file_exists", "path": "a.txt", "contains": "x"},
        {"type": "file_not_exists", "path": "a.txt", "pattern": "x"},
        {"type": "file_contains", "path": "a.txt", "contains": "x", "pattern": "x"},
        {"type": "file_matches_regex", "path": "a.txt", "pattern": "x", "contains": "x"},
    ],
)
def test_validator_rejects_fields_its_type_ignores(payload: dict) -> None:
    with pytest.raises(ValidationError, match="does not use field"):
        TaskValidator.model_validate(payload)


def test_file_not_contains_requires_contains() -> None:
    with pytest.raises(ValidationError, match="requires contains"):
        TaskValidator.model_validate({"type": "file_not_contains", "path": "a.txt"})


def test_custom_validator_may_carry_any_match_fields() -> None:
    validator = TaskValidator.model_validate(
        {"type": "custom.ui_check", "contains": "Save", "pattern": "^S"}
    )

    assert validator.type == "custom.ui_check"


# --- metric gates ----------------------------------------------------------------------


@pytest.mark.parametrize("threshold", [math.nan, math.inf])
def test_gate_rejects_non_finite_threshold(threshold: float) -> None:
    with pytest.raises(ValidationError, match="finite"):
        MetricSelection(primary="task_success", required_gates={"task_success": threshold})


def test_ratio_gate_must_be_within_unit_interval() -> None:
    with pytest.raises(ValidationError, match=r"within \[0, 1\]"):
        MetricSelection(primary="task_success", required_gates={"task_success": 85})


def test_ratio_gate_accepts_fraction() -> None:
    selection = MetricSelection(primary="task_success", required_gates={"task_success": 0.85})

    assert selection.required_gates == {"task_success": 0.85}


def test_report_groups_reject_duplicates() -> None:
    with pytest.raises(ValidationError, match="duplicate report_groups"):
        MetricSelection(primary="task_success", report_groups=["tool", "tool"])


# --- CLI ------------------------------------------------------------------------------

runner = CliRunner()


def test_cli_validate_taskpack_plain_output_when_piped() -> None:
    result = runner.invoke(app, ["validate-taskpack", str(DEMO_TASKPACK)])

    assert result.exit_code == 0
    assert result.stdout.splitlines()[0] == "OK taskpack=desktop_basics@v1"
    assert "Task IDs: rename_todo" in result.stdout
    assert "─" not in result.stdout  # no box-drawing characters in piped output


def test_cli_validate_experiment_reports_bundle() -> None:
    result = runner.invoke(app, ["validate-experiment", str(DEMO_EXPERIMENT)])

    assert result.exit_code == 0
    assert result.stdout.startswith("OK experiment=openclaw_prompt_ab_v1")
    assert "TaskPack: desktop_basics@v1 (1 tasks)" in result.stdout


def test_cli_failure_exits_nonzero_with_message(tmp_path: Path) -> None:
    result = runner.invoke(app, ["validate-prompt", str(tmp_path / "missing.yaml")])

    assert result.exit_code == 1
    assert "FAILED Validation: config file does not exist" in result.output


def test_cli_render_prompt_writes_plain_messages() -> None:
    result = runner.invoke(
        app,
        [
            "render-prompt",
            str(DEMO_PROMPT),
            "--var",
            "task_query=Rename the file",
            "--var",
            "workspace_path=/tmp/ws",
        ],
    )

    assert result.exit_code == 0
    assert "--- user ---" in result.stdout
    assert "Task query: Rename the file" in result.stdout


def test_cli_metrics_lists_registry() -> None:
    result = runner.invoke(app, ["metrics", "--category", "tool"])

    assert result.exit_code == 0
    assert "tool_success" in result.stdout
