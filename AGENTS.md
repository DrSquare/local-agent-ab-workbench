# Codex / Coding Agent Instructions

This repository is designed to be friendly for Codex-style coding agents.

## Project goal

Build a local offline A/B testing and debugging workbench for desktop AI agents.

## Current modules

- Modules 1-2: schemas and validation (experiment, prompt object, taskpack, validator
  contracts, metric registry, playground and tracing contracts, CLI validators).
- Module 3: `agent_ab.telemetry` — trace/span schema, recorder, JSONL + SQLite trace store.
- Module 4: `agent_ab.runner` — runner core, `mock` and `generic_cli` adapters, validator
  executor, metrics and gates. This is the only package that executes agents.
- Evaluators: `agent_ab.schemas.evaluators` (judges, deepeval catalog, custom metric configs;
  pure data) and `agent_ab.runner.evaluators` (runs deepeval, code, and LLM-judge metrics).
  deepeval is optional (`.[eval]`), imported lazily, and never allowed to pick a default model.
  API keys stay out of traces, results, and API responses.
- Harnesses and sandboxes: `agent_ab.schemas.harness` and `agent_ab/harnesses/*.yaml` (how
  to drive pi, OpenClaw, Hermes; tool-name mapping; pure data),
  `agent_ab.schemas.sandbox` (local, docker, kubernetes config), and
  `agent_ab.runner.sandbox` (runs the agent process in a container or pod and copies the
  workspace back). New agents should get a harness profile, not a new adapter.
- Modules 5-6: `agent_ab.server` — FastAPI app (127.0.0.1 only), background runs, Playground.
- Modules 7-9: `agent_ab/web` — dependency-free HTML/CSS/JS GUI.

Agent execution belongs in `agent_ab.runner` only. Schemas must not execute anything.
Treat all agent output as untrusted: the GUI inserts it as text, never as HTML.

## Coding rules

- Use Python 3.11+.
- Use Pydantic v2 for schemas.
- Keep YAML configs human-readable.
- Reject unknown config keys with `extra="forbid"`.
- Keep the system offline-first.
- Do not add cloud-only dependencies.
- Write tests for every new schema rule.

## Commands

```bash
python -m pip install -e '.[dev]'
python -m pytest              # add --deepeval to run the deepeval tests
agent-ab validate-experiment experiments/demo_openclaw_prompt_ab.yaml
agent-ab validate-taskpack taskpacks/desktop_basics/tasks.yaml
agent-ab metrics
agent-ab harnesses
agent-ab run experiments/demo_mock_ab.yaml
agent-ab serve
```

## Next recommended task

Module 11: enforce guardrails (allowed paths, blocked commands, network policy) while agents
run, instead of only detecting violations in traces afterwards.
