"""Module 6: Playground request contracts, candidate saving, and saved views."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import Field, field_validator

from agent_ab.config import load_experiment, load_prompt_object
from agent_ab.runner import RunOverrides
from agent_ab.schemas.common import (
    GenerationParameters,
    ModelConfig,
    StrictBaseModel,
    ToolPolicyOverride,
    is_identifier,
)
from agent_ab.schemas.prompt_object import PromptMessage, PromptObject

_SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,80}$")


class PlaygroundEdits(StrictBaseModel):
    """What the user changed relative to the selected variant. ``None`` keeps the original."""

    messages: list[PromptMessage] | None = None
    model: ModelConfig | None = None
    parameters: GenerationParameters | None = None
    tool_policy: ToolPolicyOverride | None = None
    timeout_seconds: int | None = Field(default=None, ge=1, le=3600)

    def to_overrides(self) -> RunOverrides:
        return RunOverrides(
            messages=self.messages,
            model=self.model,
            parameters=self.parameters,
            tool_policy=self.tool_policy,
            timeout_seconds=self.timeout_seconds,
        )


class PlaygroundRunRequest(StrictBaseModel):
    experiment: str
    variant: str
    task_id: str
    repetitions: int = Field(default=1, ge=1, le=20)
    edits: PlaygroundEdits = Field(default_factory=PlaygroundEdits)
    source_trace_id: str | None = None


class SaveCandidateRequest(StrictBaseModel):
    experiment: str
    base_variant: str
    new_variant: str
    label: str = Field(..., min_length=1)
    prompt_id: str
    prompt_version: int = Field(default=1, ge=1)
    edits: PlaygroundEdits = Field(default_factory=PlaygroundEdits)
    overwrite: bool = False

    @field_validator("new_variant")
    @classmethod
    def variant_key_is_safe(cls, value: str) -> str:
        if not value or not value.replace("_", "").replace("-", "").isalnum():
            raise ValueError("variant key must be letters, digits, '-' or '_'")
        return value

    @field_validator("prompt_id")
    @classmethod
    def prompt_id_is_identifier(cls, value: str) -> str:
        if not is_identifier(value):
            raise ValueError("prompt_id must start with a letter: letters, digits, '.', '_', '-'")
        return value


class PlaygroundView(StrictBaseModel):
    """PG-9: a saved Playground state."""

    name: str
    experiment: str
    variant: str
    task_id: str
    edits: PlaygroundEdits = Field(default_factory=PlaygroundEdits)
    last_run_id: str | None = None
    last_trace_id: str | None = None
    notes: str | None = None
    saved_at: datetime | None = None

    @field_validator("name")
    @classmethod
    def name_is_safe(cls, value: str) -> str:
        if not _SAFE_NAME.match(value):
            raise ValueError("view name may use letters, digits, '.', '_', '-' (max 80)")
        return value


def save_candidate(
    request: SaveCandidateRequest, experiment_path: Path, prompts_dir: Path
) -> dict[str, Any]:
    """PG-8: write the edited prompt as a PromptObject and a new experiment with the variant.

    The original experiment file is never modified. The new experiment keeps the original
    baseline as primary and makes the new variant the candidate.
    """

    experiment = load_experiment(experiment_path)
    if request.base_variant not in experiment.agents:
        raise ValueError(f"unknown base variant: {request.base_variant}")
    if request.new_variant in experiment.agents:
        raise ValueError(f"variant '{request.new_variant}' already exists in the experiment")

    base = experiment.agents[request.base_variant]
    base_prompt_path = experiment.prompt_paths(experiment_path.parent)[request.base_variant]
    base_prompt = load_prompt_object(base_prompt_path)

    data = base_prompt.model_dump(mode="json", by_alias=True)
    data.update(
        id=request.prompt_id,
        version=request.prompt_version,
        description=f"Saved from Playground ({experiment.name}/{request.base_variant}).",
    )
    if request.edits.messages is not None:
        data["messages"] = [
            m.model_dump(mode="json", by_alias=True) for m in request.edits.messages
        ]
        data["variables"] = []
    if request.edits.model is not None:
        data["model"] = request.edits.model.model_dump(mode="json", by_alias=True)
    if request.edits.parameters is not None:
        data["parameters"] = request.edits.parameters.model_dump(mode="json", by_alias=True)
    prompt = PromptObject.model_validate(data)

    prompt_path = prompts_dir / f"{request.prompt_id}.yaml"
    new_experiment_path = experiment_path.with_name(
        f"{experiment_path.stem}__{request.new_variant}.yaml"
    )
    for path in (prompt_path, new_experiment_path):
        if path.exists() and not request.overwrite:
            raise FileExistsError(f"{path.name} already exists; pass overwrite to replace it")

    variant_data = base.model_dump(mode="json", by_alias=True)
    variant_data["label"] = request.label
    variant_data["prompt_object"] = Path(
        _relative(prompt_path, new_experiment_path.parent)
    ).as_posix()
    if request.edits.model is not None:
        variant_data["model_override"] = request.edits.model.model_dump(mode="json", by_alias=True)
    if request.edits.tool_policy is not None:
        variant_data["tool_policy_override"] = request.edits.tool_policy.model_dump(
            mode="json", by_alias=True
        )

    exp_data = experiment.model_dump(mode="json", by_alias=True)
    exp_data["name"] = f"{experiment.name}__{request.new_variant}"
    exp_data["agents"][request.new_variant] = variant_data
    exp_data["baseline"]["candidate_variant"] = request.new_variant
    new_experiment = type(experiment).model_validate(exp_data)

    prompts_dir.mkdir(parents=True, exist_ok=True)
    prompt.to_yaml_file(prompt_path)
    new_experiment.to_yaml_file(new_experiment_path)
    return {
        "prompt_path": str(prompt_path),
        "experiment_path": str(new_experiment_path),
        "experiment_id": new_experiment_path.stem,
        "variant": request.new_variant,
    }


def _relative(path: Path, start: Path) -> str:
    import os

    return os.path.relpath(path, start)


class ViewStore:
    def __init__(self, root: Path) -> None:
        self.root = root

    def list(self) -> list[PlaygroundView]:
        if not self.root.exists():
            return []
        views = []
        for path in sorted(self.root.glob("*.json")):
            try:
                views.append(PlaygroundView.model_validate_json(path.read_text(encoding="utf-8")))
            except ValueError:
                continue
        return sorted(
            views, key=lambda v: v.saved_at or datetime.min.replace(tzinfo=UTC), reverse=True
        )

    def save(self, view: PlaygroundView) -> PlaygroundView:
        self.root.mkdir(parents=True, exist_ok=True)
        view = view.model_copy(update={"saved_at": datetime.now(UTC)})
        (self.root / f"{view.name}.json").write_text(
            view.model_dump_json(indent=2), encoding="utf-8"
        )
        return view

    def delete(self, name: str) -> bool:
        if not _SAFE_NAME.match(name):
            return False
        path = self.root / f"{name}.json"
        if path.exists():
            path.unlink()
            return True
        return False


def view_json(view: PlaygroundView) -> dict[str, Any]:
    return json.loads(view.model_dump_json())
