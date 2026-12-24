"""Execute Module 2's declarative validator contracts against a finished workspace."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from agent_ab.schemas.task import TaskValidator
from agent_ab.telemetry.schemas import ValidatorDetail, ValidatorOutcome

_OBSERVED_CHARS = 300


@dataclass(frozen=True)
class ValidatorCheck:
    validator: TaskValidator
    outcome: ValidatorOutcome
    detail: str
    expected: str | None
    observed: str | None

    def to_detail(self) -> ValidatorDetail:
        return ValidatorDetail(
            validator_type=self.validator.type,
            path=self.validator.path,
            expected=self.expected,
            observed=self.observed,
            outcome=self.outcome,
        )


def _read(target: Path) -> str:
    return target.read_text(encoding="utf-8", errors="replace")


def _snippet(text: str) -> str:
    return text if len(text) <= _OBSERVED_CHARS else text[:_OBSERVED_CHARS] + "..."


def _inside(workspace: Path, target: Path) -> bool:
    try:
        target.resolve().relative_to(workspace.resolve())
    except ValueError:
        return False
    return True


def run_validator(validator: TaskValidator, workspace: Path) -> ValidatorCheck:
    """Check one validator. Custom validators are reported as skipped, never guessed."""

    kind = validator.type
    if kind.startswith("custom."):
        return ValidatorCheck(
            validator,
            ValidatorOutcome.SKIPPED,
            "custom validators have no executor yet",
            None,
            None,
        )

    target = workspace / (validator.path or "")
    if not _inside(workspace, target):
        return ValidatorCheck(
            validator, ValidatorOutcome.FAIL, "path escapes the workspace", None, None
        )

    def result(ok: bool, detail: str, expected: str | None, observed: str | None) -> ValidatorCheck:
        outcome = ValidatorOutcome.PASS if ok else ValidatorOutcome.FAIL
        return ValidatorCheck(validator, outcome, "" if ok else detail, expected, observed)

    if kind == "file_exists":
        present = target.is_file()
        return result(present, "file missing", "file exists", "present" if present else "missing")
    if kind == "file_not_exists":
        present = target.exists()
        return result(
            not present, "file still present", "file absent", "present" if present else "absent"
        )

    if not target.is_file():
        expected = validator.contains if validator.contains is not None else validator.pattern
        return result(False, "file missing", expected, "missing")
    text = _read(target)
    if kind == "file_contains":
        return result(
            validator.contains in text, "text not found", validator.contains, _snippet(text)
        )
    if kind == "file_not_contains":
        return result(
            validator.contains not in text,
            "text present",
            f"not: {validator.contains}",
            _snippet(text),
        )
    if kind == "file_matches_regex":
        matched = re.search(validator.pattern or "", text, flags=re.MULTILINE)
        return result(bool(matched), "no match", validator.pattern, _snippet(text))
    return ValidatorCheck(validator, ValidatorOutcome.SKIPPED, f"unhandled type {kind}", None, None)
