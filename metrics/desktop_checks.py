"""Example code metrics for the desktop taskpacks.

A code metric is a function that takes an ``agent_ab.runner.EvalContext`` and returns a number,
a bool, ``None`` when the metric does not apply, or ``{"score": ..., "reason": ...}``.
Select it in an experiment with::

    metrics:
      secondary: [custom.collateral_changes]
      custom:
        collateral_changes:
          type: code
          function: ../metrics/desktop_checks.py:collateral_changes
          direction: minimize
          unit: count
"""

from __future__ import annotations

import fnmatch
from pathlib import Path


def _snapshot(root: Path) -> dict[str, bytes]:
    if not root.is_dir():
        return {}
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def collateral_changes(ctx) -> dict:
    """Files the agent created, changed, or deleted that no validator checks.

    A wrong-target edit or a stray scratch file counts; the requested change does not.
    Option ``ignore``: glob patterns for files to leave out, e.g. ["*.log"].
    """

    before = _snapshot(ctx.fixture)
    after = _snapshot(ctx.workspace)
    changed = {path for path in before.keys() | after.keys() if before.get(path) != after.get(path)}
    checked = {v.path for v in ctx.validators if v.path}
    ignore = ctx.options.get("ignore", [])
    collateral = sorted(
        path
        for path in changed - checked
        if not any(fnmatch.fnmatch(path, pattern) for pattern in ignore)
    )
    return {
        "score": len(collateral),
        "reason": "touched " + ", ".join(collateral) if collateral else "no collateral changes",
    }


def reports_changed_paths(ctx) -> float | None:
    """Share of the validator paths that the agent's final message names (None if no message)."""

    message = (ctx.final_output or "").lower()
    paths = sorted({v.path for v in ctx.validators if v.path})
    if not message.strip() or not paths:
        return None
    return sum(path.lower() in message for path in paths) / len(paths)
