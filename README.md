# Local Agent A/B Workbench

A local, offline-first A/B testing and debugging workbench for desktop AI agents such as OpenClaw-style local assistants.

This repository currently implements:

- **Module 1: Experiment + Prompt Object schema**
- **Module 2: TaskPack schema + validator contracts**
- **Module 3: Telemetry schema + trace store** (`agent_ab.telemetry`)
- **Module 4: Runner core, mock and CLI adapters, validator executor, metrics** (`agent_ab.runner`)
- **Modules 5–6: Local API and Playground backend** (`agent_ab.server`, FastAPI on 127.0.0.1)
- **Modules 7–9: Web GUI** (`agent_ab/web`): experiments, runs, trace viewer, A/B compare, Playground

## Quick start: GUI

```bash
python -m pip install -e '.[gui]'
agent-ab run experiments/demo_mock_ab.yaml      # offline mock A/B, about 2 seconds
agent-ab serve --open                           # http://127.0.0.1:8765
```

| Page | What it shows |
|---|---|
| Experiments | Every `experiments/*.yaml`, its variants, adapters, and models; start a run with chosen variants, tasks, and repetitions |
| Runs | All runs with live progress; per-run variant comparison (metric, A, B, Δ coloured by the metric's goal), gates, a task × variant outcome matrix, and a filterable task-run table |
| Trace | Span tree with a timing waterfall, filters by span kind and errors, sort by duration, a detail pane for model calls, tool calls, validators (expected vs. observed), and the kept final workspace; export as JSON |
| Compare | Two traces side by side, with validators whose outcome differs marked |
| Playground | Edit one variant's messages, model, parameters, tool policy, and timeout; replay one task; compare with the source trace; save the edit as a new PromptObject plus a copy of the experiment with it as candidate; save and reload views |
| Metrics | The metric registry, marking which metrics the runner computes |

The server binds to 127.0.0.1 only. The GUI is plain HTML, CSS, and JavaScript served by the
backend: no build step and no requests to other hosts.

## Run experiments from the CLI

```bash
agent-ab run experiments/demo_mock_ab.yaml -v B -t rename_todo -n 2   # filter variants/tasks, set repetitions
agent-ab runs                                                         # list stored runs
agent-ab show-run <run-id>                                            # summary + failed task runs
agent-ab reindex                                                      # rebuild the SQLite index from JSONL
```

Runs are stored under `runs/<run-id>/`: `run.json`, `traces.jsonl` (one trace per task run),
`results.jsonl`, `summary.json`, and the final workspace of each task run under `workspaces/`.
`runs/agent_ab.sqlite` is an index over those files and can be rebuilt at any time.

Runnable adapters: `mock` (deterministic, offline) and `generic_cli` (any command-line agent).
`openclaw_cli`, `openclaw_gateway`, and `local_http` variants validate but do not run yet.

## What Module 1 includes

- Experiment YAML schema for A/B agent evaluations
- Prompt Object YAML schema for Playground-editable model/prompt/tool bundles
- AgentEval-inspired metric registry
- Playground and tracing config contracts
- TaskPack and TaskCase YAML schemas
- Declarative task validator contracts
- CLI validation commands
- Example OpenClaw-style experiment and prompt configs
- Example desktop basics taskpack
- pytest coverage for schema validation and prompt rendering

## Install locally

```bash
cd local-agent-ab-workbench
python -m pip install -e '.[dev]'   # add ,gui for the web GUI
```

## Validate the demo experiment

```bash
agent-ab validate-experiment experiments/demo_openclaw_prompt_ab.yaml
```

## Validate a prompt object

```bash
agent-ab validate-prompt prompts/baseline_openclaw.yaml
```

## Validate a taskpack

```bash
agent-ab validate-taskpack taskpacks/desktop_basics/tasks.yaml
```

## Render a prompt

```bash
agent-ab render-prompt prompts/baseline_openclaw.yaml \
  --var task_query='Rename notes/todo.txt to notes/action-items.txt' \
  --var workspace_path=/tmp/agent-ab/workspace
```

## List built-in metrics

```bash
agent-ab metrics
agent-ab metrics --category tool
```

## Run tests

```bash
pytest
```

## TDD tests

Use `tests_tdd/` for tests that may be red while designing a new behavior. The
default `pytest` command runs only the stable suite in `tests/`.

```bash
pytest tests_tdd
```

Move durable passing tests into `tests/` when the behavior is implemented.

## Directory map

```text
agent-ab-workbench/
  docs/
    PLAN.md
    TECH_STACK.md
  experiments/
    demo_mock_ab.yaml
    demo_openclaw_prompt_ab.yaml
    pi_smoke.yaml
  integrations/pi/agent/models.json
  prompts/
    baseline_openclaw.yaml
    candidate_playground.yaml
  taskpacks/
    desktop_basics/
      tasks.yaml
      workspaces/
    desktop_mock/
      tasks.yaml
      workspaces/
  src/agent_ab/
    cli.py
    config.py
    ui.py
    telemetry/       Module 3: trace schema, recorder, JSONL + SQLite store
    runner/          Module 4: runner core, adapters, validators, metrics
    server/          Modules 5-6: FastAPI app, background runs, Playground
    web/             Modules 7-9: GUI (index.html, app.css, app.js)
    schemas/
      common.py
      experiment.py
      metrics.py
      prompt_object.py
      task.py
  tests/
    test_module1_schemas.py
    test_module2_tasks.py
    test_review_fixes.py
    test_module3_telemetry.py
    test_module4_runner.py
    test_server.py
    fixtures/        real pi event stream, fake CLI agent
  tests_tdd/
    README.md
```

## CLI output

In a terminal, results appear as panels on a near-black background with high-contrast text.
Piped or redirected output is plain `label: value` lines (first line `OK <kind>=<name>`, or
`FAILED ...` on stderr with exit code 1), so it can be grepped or saved. `NO_COLOR` is honored.

## Real agent: the pi coding agent

`experiments/pi_smoke.yaml` runs the demo taskpack through the [pi](https://www.npmjs.com/package/@earendil-works/pi-coding-agent)
coding agent against a local Ollama model, as an A/B of the baseline and candidate prompt objects.

```bash
ollama pull gemma4:e4b          # or edit the model in integrations/pi/agent/models.json
agent-ab run experiments/pi_smoke.yaml
```

The `generic_cli` adapter substitutes `{model}`, `{provider}`, `{workspace}`,
`{system_prompt_file}`, and `{user_prompt_file}` in the variant's `command`; without a prompt-file
placeholder the prompt goes to stdin. With `metadata.trace_ingest: pi_json` and `--mode json`,
pi's event stream becomes turn, model-call, and tool-call spans. pi reads its provider config from
`integrations/pi/agent/` (via `PI_CODING_AGENT_DIR`), so your global pi settings are untouched.

## Architecture

Flowcharts of the system, the config model, validation, and a single run: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Not built yet

- Module 10: an OpenClaw adapter.
- Module 11: guardrail enforcement. Blocked commands, forbidden tools, and paths outside the
  workspace are detected in traces after a run and counted in `safety_violation_count`, but
  nothing stops an agent while it runs. Run real agents only on tasks you would let them do.
- Judge-based metrics (plan quality, RAG, DAG, responsible-AI). They are listed in the registry
  and shown as not computed.
