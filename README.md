# Local Agent A/B Workbench

A local, offline-first A/B testing and debugging workbench for desktop AI agents such as OpenClaw-style local assistants.

This repository currently implements:

- **Module 1: Experiment + Prompt Object schema**
- **Module 2: TaskPack schema + validator contracts**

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
python -m pip install -e '.[dev]'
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
    demo_openclaw_prompt_ab.yaml
  prompts/
    baseline_openclaw.yaml
    candidate_playground.yaml
  taskpacks/
    desktop_basics/
      tasks.yaml
      workspaces/
  src/agent_ab/
    cli.py
    config.py
    ui.py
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
  tests_tdd/
    README.md
```

## CLI output

In a terminal, results appear as panels on a near-black background with high-contrast text.
Piped or redirected output is plain `label: value` lines (first line `OK <kind>=<name>`, or
`FAILED ...` on stderr with exit code 1), so it can be grepped or saved. `NO_COLOR` is honored.

## Smoke test with the pi coding agent

`experiments/pi_smoke.yaml` runs the demo taskpack through the [pi](https://www.npmjs.com/package/@earendil-works/pi-coding-agent)
coding agent (`pi -p`) against a local Ollama model, as an A/B of the baseline and candidate
prompt objects. The harness lives outside the package because Modules 1–2 must not execute agents.

```bash
ollama pull gemma4:e4b          # or edit the model in integrations/pi/agent/models.json
python scripts/pi_smoke_run.py experiments/pi_smoke.yaml
```

pi reads its provider config from `integrations/pi/agent/` (via `PI_CODING_AGENT_DIR`), so your
global pi settings are untouched. Results are appended to `runs/pi_smoke/results.jsonl`.

## Architecture

Flowcharts of the system, the config model, validation, and a single run: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Next module

Module 3 should add the telemetry schema and trace store so future runner work can emit typed local spans.
