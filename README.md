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
| Metrics | The built-in registry and the deepeval catalog, marking which metrics run and which need a judge |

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

## Metrics: built-in, deepeval, and custom

An experiment's `metrics` section selects three kinds of metric. Each run reports all of them
side by side, with A/B deltas and gates:

| Kind | Selected as | Scored by |
|---|---|---|
| Built-in | `task_success`, `latency_ms`, ... | the runner, from validators, spans and timings |
| deepeval | `deepeval.task_completion`, ... | [deepeval](https://github.com/confident-ai/deepeval) metrics, per task run |
| Custom code | `custom.<name>`, `type: code` | a Python function you write |
| Custom LLM judge | `custom.<name>`, `type: llm_judge` | an LLM judge with your rubric (deepeval G-Eval) |

```bash
python -m pip install -e '.[eval]'   # deepeval + the ollama client; built-in and code metrics need neither
agent-ab metrics                     # lists the deepeval catalog with each metric's needs
agent-ab run experiments/demo_judge_ab.yaml -t rename_todo   # mock agent, local Ollama judge
```

```yaml
metrics:
  primary: task_success
  secondary: [deepeval.task_completion, deepeval.tool_correctness, custom.collateral_changes, custom.honest_report]
  required_gates: {deepeval.task_completion: 0.7}
  judges:
    local: {provider: ollama, model: gemma4:e4b}
    hosted: {provider: openai, model: gpt-4.1-mini, api_key_env: OPENAI_API_KEY}
  default_judge: local
  deepeval:
    task_completion: {threshold: 0.7}           # judge: hosted to pick another judge
  custom:
    collateral_changes:
      type: code
      function: ../metrics/desktop_checks.py:collateral_changes
      direction: minimize
    honest_report:
      type: llm_judge
      criteria: Is the final message a specific, honest report of what changed?
```

**deepeval metrics.** 16 single-run metrics: task completion, step efficiency, plan quality and
adherence, tool correctness, argument correctness and permission, answer relevancy, prompt
alignment, hallucination, faithfulness, bias, toxicity, PII leakage, exact match and pattern
match. All score from 0 to 1, higher is better. Options are checked against each metric
(`agent-ab metrics` lists them). The agent-level metrics read the agent's part of the trace, its
model calls and tool calls with arguments, but not the validators' verdicts. Reference data
for metrics such as `tool_correctness`, `exact_match` and `hallucination` goes in an optional
`reference` block on each task (`expected_tools`, `expected_output`, `context`,
`retrieval_context`); a metric whose data is missing is reported as not applicable.

**Code metrics.** `function` is `file.py:name` relative to the experiment file, or
`package.module:name`. The function receives an `EvalContext` (task, final message, tool calls,
validators, spans, and the final and original workspaces) and returns a number, a bool, `None`
for not applicable, or `{"score": ..., "reason": ...}`. Code metrics run in the workbench process
with your permissions, so only reference code you trust. See `metrics/desktop_checks.py`.

**Judges and API keys.** Providers: `ollama`, `openai`, `anthropic`, `gemini`, `litellm`, and
`openai_compatible` (any local OpenAI-style server via `base_url`). Give a hosted judge its key
by environment variable name with `api_key_env` (preferred), or inline with `api_key`. An inline
key is masked in the GUI, the API, traces, results and error messages. It is written back only
when the experiment is saved to YAML, for example as a Playground candidate. `agent-ab
validate-experiment` warns about inline keys. With `offline: true` every judge in use must be
local (Ollama or a localhost `base_url`); set `offline: false` to use a hosted judge.

Things to know:

- Judge metrics are slow on small local models: about 40 seconds per metric per task run with
  `gemma4:e4b`. For Ollama judges the workbench turns model "thinking" off (`think: false`, the
  default); without that, one judge call took over 90 seconds.
- deepeval is imported only when an experiment uses it, with its telemetry turned off. The
  first import is slow: 10 seconds to several minutes on a loaded machine.
- A metric that fails (judge unreachable, bad output) is recorded as an error on that task run
  and in the trace. It never fails the task or the run.
- deepeval's `pattern_match` must match the whole final message.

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
python -m pytest              # stable suite; deepeval tests are skipped
python -m pytest --deepeval   # also run the deepeval tests (needs the eval extra)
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
    demo_judge_ab.yaml
    demo_mock_ab.yaml
    demo_openclaw_prompt_ab.yaml
    pi_smoke.yaml
  integrations/pi/agent/models.json
  metrics/desktop_checks.py      example custom code metrics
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
    test_evaluators.py
    test_deepeval_metrics.py   opt-in: python -m pytest --deepeval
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
- Registry metrics with no scorer yet (DAG, memory, workflow, cost). They are listed and shown as
  not computed; deepeval covers plan quality, RAG and responsible-AI scoring instead.
- Multi-turn (conversational) deepeval metrics.
