# Connecting an agent: harness profiles

A harness profile tells the workbench how to drive an existing agent CLI for one task. It
covers four things:

- the command line;
- how the prompt reaches the agent;
- how the agent is told which tools it may use;
- how its output is read back into trace spans.

Built-in profiles live in `src/agent_ab/harnesses/`. List them with `agent-ab harnesses`, and
show one in full with `agent-ab harnesses pi`.

| Profile | Command | Prompt | Tools | Output read as |
|---|---|---|---|---|
| `pi` | `pi --mode json -p ...` | `--append-system-prompt <file>` plus `@<user file>` | `--tools ls,read,...` (allow list); `--no-tools` | `pi_json` events: turns, model calls, tool calls, tokens |
| `hermes` | `hermes chat --oneshot --format stream-json ...` | system and user text together in `--query-file` | `--toolsets file,terminal,...` | `hermes_stream_json` events: model text, tool calls, run-total tokens |
| `openclaw` | `openclaw agent exec --json ...` | system and user text together in `--message-file` | `--config-override {"tools":{"deny":[...]}}` (deny list) | `openclaw_json`: final answer and token usage, as one summary span |

What each profile was checked against is in its `verified:` field:

- **pi** was run end to end here (pi 0.74.2).
- **Hermes and OpenClaw** follow their published CLI docs, as of 2026-12-29. They were
  tested only with stand-in programs that print the documented formats, because neither
  agent was installed. Run one task with each before relying on it.

## Using a profile

```yaml
agents:
  A:
    label: pi_baseline
    harness: pi                       # built-in name, or a path such as harnesses/my_agent.yaml
    prompt_object: ../prompts/baseline_openclaw.yaml
    model_override: {provider: ollama, name: "gemma4:e4b"}
    tool_policy_override:             # optional: change the prompt's tool set for this variant
      allow_tools: [shell]
      block_tools: [browser_localhost]
    harness_options:                  # optional
      extra_args: [--some-flag, value]
      tool_map: {browser_localhost: browser}
      output: text                    # override how output is read
    env:
      PI_CODING_AGENT_DIR: ../integrations/pi/agent   # paths are relative to the experiment
```

Selecting `harness:` makes the variant a `generic_cli` variant. `adapter: openclaw_cli` with
no command means `harness: openclaw`. A variant sets either `harness` or a raw `command`,
not both.

`agent-ab validate-experiment <file>` prints, for each agent variant:

- its harness;
- where it runs (local, docker or kubernetes);
- the tools it gets, in the agent's own names;
- the exact command line, with per-run paths shown as `<workspace>`, `<prompt_file>` and so
  on.

## Tools

Tools are configured once, in workbench names, and translated for each agent.

1. **The prompt object's `tools:` list decides the starting set.** Tools with `enabled: true`
   and a policy other than `block` are on.
2. **The variant's `tool_policy_override` adjusts that set.** `allow_tools` adds or re-enables
   tools; `block_tools` removes them. The Playground's tool-policy editor changes the same
   thing for a single run.
3. **The profile's `tools.map` translates names.** Workbench names become the agent's own
   names: `shell` becomes `bash` for pi, `terminal` for Hermes, and `exec` for OpenClaw. A
   name that is already native (pi's `grep`) passes through as is.
   `harness_options.tool_map` adds or replaces entries for one variant.
4. **Allow-list agents (pi, Hermes) receive the enabled tools.** If tools are configured but
   none is enabled, pi gets `--no-tools`.
5. **Deny-list agents (OpenClaw) receive the blocked tools.** They also receive any known
   native tool that isn't enabled.
6. **With no tool configuration at all, the agent keeps its own defaults.** That means no
   `tools:` in the prompt and no override.

Standard workbench tool names: `list_files`, `read_file`, `write_file`, `edit_file`,
`search_files`, `find_files`, `shell`, `web_search`, `web_fetch`, `browser`,
`code_execution` and `memory`.

An enabled tool with no mapping in an allow-list profile is a validation error, not a silent
drop. The error names the fix: add a `tool_map` entry, or block the tool. For deny-list
profiles, a blocked tool with no known native name can't be switched off. `validate-experiment`
warns about it, and the trace scan still flags any use of it.

Every tool call in a trace keeps the name the agent reported (`tool_name`) and also gets the
workbench name (`canonical_name`): pi's `bash`, Hermes's `terminal` and OpenClaw's `exec` all
become `shell`. Metrics that compare tool use, such as deepeval's `tool_correctness`, use
the workbench name, so a pi variant and a Hermes variant are scored against the same
`expected_tools`. Write `expected_tools` in workbench names. The GUI shows both.

The workbench name comes from reversing `tools.map` wherever one workbench name maps to one
native name. When the names in the agent's events differ from its flag values, add
`tools.trace_names`. Hermes needs it: `--toolsets file` enables six tools, and its events say
`read_file` or `patch`. A key ending in `*` matches a prefix (`browser_*: browser`). Names
with no entry stay as they are.

After the run, the trace scan counts calls to blocked tools under both names, so pi's `bash`
counts when `shell` is blocked. The final tool list is also written to `{tools_json_file}`
(and `AGENT_AB_TOOLS_FILE`) for wrappers that want more than names: kind, policy,
description and allowed paths.

## Writing your own profile

Copy a built-in profile, or start from this one:

```yaml
id: my_agent
description: My agent, one-shot.
verified: my-agent 1.2 --help, 2026-12-29
command:                      # a list, so quoting never depends on the shell
  - my-agent
  - run
  - --model
  - "{provider}/{model}"
  - --workdir
  - "{workspace}"
  - --instructions-file
  - "{system_prompt_file}"
  - "{tool_args}"             # where tools.args go (default: the end)
  - "{extra_args}"            # where harness_options.extra_args go (default: the end)
  - "{user_prompt_file}"
env:
  MY_AGENT_HOME: "{state_dir}"  # fresh per task run, so no state leaks between runs
tools:
  mode: allow                 # or deny
  args: ["--tools", "{tools}"]
  none_args: ["--no-tools"]
  format: csv                 # or json
  map: {shell: sh, read_file: read}
  native: [sh, read, write]
  unmapped: error             # or drop, or pass
  # trace_names: {sh: shell}  # names in the agent's events -> workbench names, if not map's
output: text                  # pi_json, hermes_stream_json, openclaw_json
version_command: [my-agent, --version]  # recorded in run.json and traces; no placeholders
```

`agent-ab doctor` warns when the version printed names a different version number from the
`verified:` note. The `--version` flags of Hermes and OpenClaw are assumed, not checked
against their docs. If one fails, the run records the error and carries on.

Placeholders:

| Placeholder | Value |
|---|---|
| `{model}`, `{provider}` | The effective model, after any variant or Playground override |
| `{endpoint}` | The model endpoint, without a trailing slash. Ollama defaults to `http://localhost:11434`. Containers rewrite it (see SANDBOXES.md). |
| `{workspace}` | The task workspace as the agent sees it. It is also the working directory. |
| `{system_prompt_file}`, `{user_prompt_file}`, `{prompt_file}` | Rendered system and developer messages, user messages, and both together |
| `{state_dir}` | An empty per-run directory for the agent's home, config or state |
| `{tools}`, `{tools_json_file}` | The tool list in native names, and the full tool list as JSON |
| `{task_id}` | The task's id |

If a command uses no prompt-file placeholder, the user prompt is sent on stdin. An agent
with no structured output can use `output: text`: its stdout becomes the final answer, and
the trace has no per-step spans.
