"""Harness profiles: how to drive an existing agent CLI (pi, OpenClaw, Hermes, ...).

A profile is data only. It says how to build the command line for one task run, how to tell
the agent which tools it may use, and how to read the agent's output back into trace spans.
Built-in profiles live in ``agent_ab/harnesses/*.yaml``; a variant can also point at its own
profile file. Nothing here runs anything.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from enum import Enum
from typing import Any

from pydantic import Field, field_validator, model_validator

from agent_ab.schemas.common import StrictBaseModel, ToolPolicyOverride, ToolSpec

PLACEHOLDERS = {
    "model": "effective model name",
    "provider": "effective model provider",
    "endpoint": "model endpoint without a trailing slash (Ollama default http://localhost:11434)",
    "workspace": "absolute path of the task workspace (also the working directory)",
    "system_prompt_file": "file holding the rendered system and developer messages",
    "user_prompt_file": "file holding the rendered user messages",
    "prompt_file": "file holding system, developer and user messages together",
    "state_dir": "empty per-task-run directory for the agent's own home/config/state",
    "tools": "the tool list in the harness's own names, formatted per tools.format",
    "tools_json_file": "JSON file listing each tool: canonical and native name, kind, policy",
    "task_id": "the task's id",
}
SPLICE_TOOL_ARGS = "{tool_args}"
SPLICE_EXTRA_ARGS = "{extra_args}"
_PLACEHOLDER_RE = re.compile(r"\{([a-z_]+)\}")

# Canonical tool names used in prompt objects. Harness profiles map them to native names.
CANONICAL_TOOLS = {
    "list_files": "list a directory",
    "read_file": "read a file",
    "write_file": "create or overwrite a file",
    "edit_file": "edit part of a file",
    "search_files": "search file contents (grep)",
    "find_files": "find files by name or glob",
    "shell": "run shell commands",
    "web_search": "search the web",
    "web_fetch": "fetch a URL",
    "browser": "drive a browser",
    "code_execution": "run code in a sandbox",
    "memory": "persistent agent memory",
}


class OutputFormat(str, Enum):
    TEXT = "text"
    PI_JSON = "pi_json"
    HERMES_STREAM_JSON = "hermes_stream_json"
    OPENCLAW_JSON = "openclaw_json"


class ToolsMode(str, Enum):
    ALLOW = "allow"
    DENY = "deny"


class ToolsFormat(str, Enum):
    CSV = "csv"
    JSON = "json"


class UnmappedTools(str, Enum):
    ERROR = "error"
    PASS = "pass"
    DROP = "drop"


def _check_placeholders(args: list[str], allowed: set[str], where: str) -> None:
    for arg in args:
        for name in _PLACEHOLDER_RE.findall(arg):
            if name not in allowed:
                raise ValueError(
                    f"{where}: unknown placeholder {{{name}}}; "
                    f"available: {', '.join('{' + p + '}' for p in sorted(allowed))}"
                )


class HarnessTools(StrictBaseModel):
    """How the agent is told which tools it may use."""

    mode: ToolsMode = Field(
        default=ToolsMode.ALLOW,
        description="allow: pass the enabled tools. deny: pass the tools to switch off.",
    )
    args: list[str] = Field(
        default_factory=list,
        description="Arguments added when there are tools to pass, e.g. ['--tools', '{tools}'].",
    )
    none_args: list[str] = Field(
        default_factory=list,
        description="Arguments added when tools are configured but none are enabled.",
    )
    format: ToolsFormat = ToolsFormat.CSV
    separator: str = ","
    map: dict[str, str] = Field(
        default_factory=dict, description="Canonical tool name -> the harness's own name."
    )
    native: list[str] = Field(
        default_factory=list, description="Tool names the harness itself understands."
    )
    unmapped: UnmappedTools = Field(
        default=UnmappedTools.ERROR,
        description="What to do with an enabled tool that has no native name.",
    )
    trace_names: dict[str, str] = Field(
        default_factory=dict,
        description="Tool name as it appears in the agent's trace -> workbench name, for when "
        "the trace names differ from the flag values in map (hermes: --toolsets file, but "
        "events name read_file). A key ending in * matches a prefix. Entries from map that "
        "point one workbench name at one native name are added automatically.",
    )

    @field_validator("trace_names")
    @classmethod
    def trace_names_not_blank(cls, value: dict[str, str]) -> dict[str, str]:
        blank = [k for k, v in value.items() if not k.strip() or not v.strip()]
        if blank:
            raise ValueError(f"tools.trace_names has blank names: {blank}")
        return value

    @model_validator(mode="after")
    def deny_needs_args_and_names(self) -> HarnessTools:
        if self.mode == ToolsMode.DENY and self.none_args:
            raise ValueError("tools.none_args only applies to mode: allow")
        _check_placeholders(self.args, {"tools"}, "tools.args")
        _check_placeholders(self.none_args, set(), "tools.none_args")
        return self


class HarnessProfile(StrictBaseModel):
    id: str = Field(..., min_length=1)
    description: str | None = None
    docs: str | None = None
    verified: str | None = Field(
        default=None, description="What this profile was checked against, and when."
    )
    command: list[str] = Field(
        ...,
        min_length=1,
        description="Argument list; placeholders such as {model} are filled per task run. "
        "{tool_args} and {extra_args} as whole items mark where those go (default: the end).",
    )
    env: dict[str, str] = Field(default_factory=dict)
    tools: HarnessTools | None = None
    output: OutputFormat = OutputFormat.TEXT
    version_command: list[str] | None = Field(
        default=None,
        min_length=1,
        description="Argument list that prints the agent's version, e.g. [pi, --version]. "
        "Run once per variant per run; the first line goes into run.json and the traces.",
    )

    @field_validator("version_command")
    @classmethod
    def version_command_is_literal(cls, value: list[str] | None) -> list[str] | None:
        if value is not None:
            if any(not item.strip() for item in value):
                raise ValueError("version_command items must not be blank")
            if any(_PLACEHOLDER_RE.search(item) for item in value):
                raise ValueError("version_command takes no placeholders")
        return value

    @field_validator("command", mode="before")
    @classmethod
    def split_string_command(cls, value: Any) -> Any:
        if isinstance(value, str):
            return value.split()
        return value

    @model_validator(mode="after")
    def placeholders_known(self) -> HarnessProfile:
        allowed = set(PLACEHOLDERS) | {"tool_args", "extra_args"}
        _check_placeholders(self.command, allowed, f"harness {self.id} command")
        _check_placeholders(list(self.env.values()), set(PLACEHOLDERS), f"harness {self.id} env")
        for marker in (SPLICE_TOOL_ARGS, SPLICE_EXTRA_ARGS):
            embedded = [a for a in self.command if marker in a and a != marker]
            if embedded:
                raise ValueError(f"{marker} must be a whole command item, not inside {embedded[0]}")
        return self

    @property
    def executable(self) -> str:
        return self.command[0]


class HarnessOptions(StrictBaseModel):
    """Per-variant adjustments to a harness profile."""

    extra_args: list[str] = Field(default_factory=list)
    tool_map: dict[str, str] = Field(
        default_factory=dict, description="Extra or replacement canonical -> native tool names."
    )
    output: OutputFormat | None = None

    @field_validator("extra_args")
    @classmethod
    def extra_args_known_placeholders(cls, value: list[str]) -> list[str]:
        _check_placeholders(value, set(PLACEHOLDERS), "harness_options.extra_args")
        return value


@dataclass(frozen=True)
class ResolvedTools:
    """The tool set for one variant, in workbench (canonical) and harness (native) names."""

    configured: bool
    enabled: tuple[str, ...]
    blocked: tuple[str, ...]
    native_enabled: tuple[str, ...]
    native_blocked: tuple[str, ...]
    denied: tuple[str, ...]
    dropped: tuple[str, ...]  # allow: enabled but not passed; deny: blocked but not denied
    mode: str = ToolsMode.ALLOW.value
    specs: tuple[dict[str, Any], ...] = ()

    @property
    def passed(self) -> tuple[str, ...]:
        """The names handed to the agent: enabled tools (allow) or switched-off tools (deny)."""

        return self.denied if self.mode == ToolsMode.DENY.value else self.native_enabled


def _dedupe(names: list[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(names))


def _text(value: Any) -> str:
    return value.value if isinstance(value, Enum) else str(value)


def resolve_tools(
    tools: list[ToolSpec],
    policy: ToolPolicyOverride | None,
    harness: HarnessTools | None,
    tool_map: dict[str, str] | None = None,
    harness_id: str = "this harness",
) -> ResolvedTools:
    """Apply the variant's tool policy to the prompt's tools, then map names for the harness.

    Enabled = prompt tools that are enabled and not blocked, plus ``allow_tools``, minus
    ``block_tools``. ``configured`` is False when neither the prompt nor the variant says
    anything about tools: the harness then keeps its own defaults.
    """

    enabled = [t.name for t in tools if t.enabled and _text(t.policy) != "block"]
    blocked = [t.name for t in tools if t.name not in enabled]
    configured = bool(tools)
    if policy is not None:
        configured = configured or bool(policy.allow_tools or policy.block_tools)
        for name in policy.allow_tools:
            if name not in enabled:
                enabled.append(name)
        enabled = [n for n in enabled if n not in policy.block_tools]
        blocked = [n for n in [*blocked, *policy.block_tools] if n not in policy.allow_tools]

    mapping = {**(harness.map if harness else {}), **(tool_map or {})}
    native_names = set(harness.native) if harness else set()
    unmapped = harness.unmapped if harness else UnmappedTools.PASS
    mode = _text(harness.mode) if harness else ToolsMode.ALLOW.value

    def native(name: str) -> str | None:
        if name in mapping:
            return mapping[name]
        if name in native_names or _text(unmapped) == UnmappedTools.PASS.value:
            return name
        return None

    deny = mode == ToolsMode.DENY.value
    native_enabled: list[str] = []
    dropped: list[str] = []
    for name in enabled:
        mapped = native(name)
        if mapped is not None:
            native_enabled.append(mapped)
            continue
        if deny:
            continue  # tools stay on unless denied, so an enabled tool needs no native name
        if _text(unmapped) == UnmappedTools.ERROR.value:
            known = ", ".join(sorted({*mapping, *native_names})) or "none"
            raise ValueError(
                f"tool '{name}' has no {harness_id} equivalent. Map it with "
                f"harness_options.tool_map ({name}: <{harness_id} tool name>), or block it "
                f"with tool_policy_override.block_tools. Known names: {known}"
            )
        dropped.append(name)
    native_enabled_t = _dedupe(native_enabled)
    native_blocked = _dedupe(
        [m for m in (native(n) for n in blocked) if m and m not in native_enabled_t]
    )
    if deny:
        # A blocked tool without a native name cannot be switched off.
        dropped = [n for n in blocked if native(n) is None]
    denied: tuple[str, ...] = ()
    if mode == ToolsMode.DENY.value:
        universe = [n for n in (harness.native if harness else []) if n not in native_enabled_t]
        denied = _dedupe([*native_blocked, *universe])

    by_name = {t.name: t for t in tools}
    specs = []
    for name in enabled:
        spec = by_name.get(name)
        specs.append(
            {
                "name": name,
                "native_name": native(name),
                "kind": _text(spec.kind) if spec else "custom",
                "policy": _text(spec.policy) if spec else "allow",
                "description": spec.description if spec else CANONICAL_TOOLS.get(name),
                "allowed_paths": list(spec.allowed_paths) if spec else [],
            }
        )
    return ResolvedTools(
        configured=configured,
        enabled=_dedupe(enabled),
        blocked=_dedupe(blocked),
        native_enabled=native_enabled_t,
        native_blocked=native_blocked,
        denied=denied,
        dropped=_dedupe(dropped),
        mode=mode,
        specs=tuple(specs),
    )


def format_tools(names: tuple[str, ...], harness: HarnessTools | None) -> str:
    if harness is not None and _text(harness.format) == ToolsFormat.JSON.value:
        return json.dumps(list(names))
    separator = harness.separator if harness is not None else ","
    return separator.join(names)


def trace_name_map(
    harness: HarnessTools | None, tool_map: dict[str, str] | None = None
) -> dict[str, str]:
    """Tool name in an agent's trace -> workbench (canonical) name.

    Reverses ``map`` (plus the variant's ``tool_map``) where exactly one workbench name maps
    to a native name, then applies the profile's explicit ``trace_names``.
    """

    by_native: dict[str, list[str]] = {}
    for canonical, native in {**(harness.map if harness else {}), **(tool_map or {})}.items():
        by_native.setdefault(native, []).append(canonical)
    names = {native: names[0] for native, names in by_native.items() if len(names) == 1}
    if harness is not None:
        names.update(harness.trace_names)
    return names


def canonical_tool(name: str, names: dict[str, str]) -> str:
    """The workbench name for a tool the agent reported; unknown names stay as they are."""

    if name in names:
        return names[name]
    prefixes = [k for k in names if k.endswith("*") and name.startswith(k[:-1])]
    if prefixes:
        return names[max(prefixes, key=len)]
    return name
