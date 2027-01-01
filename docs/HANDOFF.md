# Handoff: review-fixes work (saved 2026-12-31)

This file is for picking the work back up in a new session, by a person or by Claude. Read it
together with `docs/REVIEW.md`, whose section 4 lists the 12 steps.

## Where things stand

- Branch: `review-fixes`, pushed up to `d244d23`. PR #17
  (https://github.com/DrSquare/local-agent-ab-workbench/pull/17) targets
  `agent-harnesses-sandboxes`.
- Steps 1–7 are committed, pushed, and green in CI on every job, including the `sandboxes` job
  (real Docker plus `kind`).
- Step 8 is written and the full suite passes (254 passed, 12 skipped), but it is **not
  committed**. Its files are staged (`git status` shows them). The Codex review of step 8 was
  started and then killed by Claude Code because the laptop ran low on memory, so step 8 has
  not been reviewed yet.
- Steps 9–12 are not started.

## Uncommitted work in the tree

Two separate changes are staged together. Commit them separately.

### 1. Step 7 fix: digest of the image that actually runs

Raised by Codex in the step 7 re-review. With `--platform` in `extra_args` or
`DOCKER_DEFAULT_PLATFORM` set, the run kept the tag and could record the digest of an image
built for another architecture.

- `src/agent_ab/runner/sandbox.py`: `_inspect_image(platform)` also reads
  `{{.Os}}/{{.Architecture}}` and treats an image built for another platform as absent.
  `_resolve_image` then pulls for the platform, or fails with
  `image X is not present for <platform> (pull: never)`. The run is always pinned to the image
  id with `--pull never`.
- `tests/fixtures/fake_docker.py`: `FAKE_DOCKER_PLATFORM` sets the local image's platform; a
  pull with `--platform` records it in `<log>.pulled_platform`.
- `tests/test_harness_sandbox.py`: three tests replace the old "keeps the tag" ones:
  `test_a_platform_in_extra_args_reaches_the_pull`,
  `test_pull_never_refuses_an_image_built_for_another_platform`,
  `test_docker_default_platform_is_honoured_too`.

Suggested commit: `Step 7 fix: pin the image built for the requested platform`.

### 2. Step 8: evaluator time limits, judge concurrency, judge cache

- Schemas:
  - `JudgeConfig.timeout_seconds` (default 120) and `max_concurrency` (default 4);
  - `CodeMetricConfig.timeout_seconds` (default 60);
  - `MetricSelection.judge_cache` (default true);
  - `EvaluatorDetail.cached`.
- `src/agent_ab/runner/code_metric_worker.py` (new): code metrics run in spawned worker
  processes. A worker is killed on timeout or cancel and reused after an ordinary error.
- `src/agent_ab/runner/evaluators.py`:
  - Judge metrics for one task run go out at once on daemon threads.
  - Each judge gets a `BoundedSemaphore`. The registry is keyed by provider, model, base_url
    and max_concurrency, and shared by every suite in the process.
  - The deadline counts from when the metric is queued, so a judge stuck on an earlier call
    can't stall the next one.
  - A result that finished after its deadline is an error.
  - `JudgeCache` stores scores in SQLite at `runs/judge_cache.sqlite`. The key leaves out API
    keys and time limits. Reasons are scrubbed before `put`.
- `src/agent_ab/runner/core.py`: opens the cache when `metrics.judge_cache` is on and closes
  the suite in `run()`'s `finally`.
- `src/agent_ab/web/app.js`: the metric detail shows "Source: judge cache" for cached scores.
- `README.md`: time limits, concurrency and the cache under "Things to know".
- `tests/test_evaluator_limits.py` (new, 13 tests).

Codex comments on step 8 already fixed (from the step 7 re-review, which saw this work): the
slot-wait deadline, scrubbing before caching, rejecting late results, and process-wide judge
limits.

## Next actions, in order

1. `git status` to confirm the staged files are still there.
2. Run `python -m ruff format --check src tests`, `python -m ruff check src tests` and
   `python -m pytest -q`. Expect 254 passed, 12 skipped.
3. Run the Codex review in the background and wait for it:
   `codex -c model='"gpt-6-astra"' review --uncommitted`.
   Fix what it reports, add tests, and re-run until it is clean.
4. Commit the step 7 fix first: `src/agent_ab/runner/sandbox.py`,
   `tests/fixtures/fake_docker.py` and `tests/test_harness_sandbox.py` hold only the platform
   change. Then commit step 8 with the rest, including this file and the `docs/REVIEW.md` and
   `docs/PLAN.md` status updates. Push, watch CI with `gh run watch`, and mark both "done" in
   the PR #17 table.
5. Step 9, secret hygiene (`docs/REVIEW.md` finding M7):
   - leave `logs/mounts/` out of kept run artifacts;
   - warn when sandbox `env` keys match `*KEY*`, `*TOKEN*` or `*SECRET*` (Kubernetes `env`
     values end up in the pod spec);
   - add `api_key_file:` as a third key source for judges, next to `api_key` and
     `api_key_env` (validator in `src/agent_ab/schemas/evaluators.py`,
     `provider_requirements`; the inline-key warning is in `src/agent_ab/cli.py` around
     line 80).
6. Steps 10–12 as listed in `docs/REVIEW.md` section 4.

## Working rules for this branch

- One step at a time: implement, test and lint, Codex review until clean, commit, push, watch
  CI. The user asked for a push after each step.
- Commit messages end with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
- Use `python -m pytest` and `PYTHONPATH=src python -m agent_ab.cli ...`. The `agent-ab` on
  PATH belongs to another checkout.
- ruff is pinned to 0.14.10 (CI checks `ruff format --check`).
- Codex: `~/.codex/config.toml` names `gpt-6.3-astra`, which the account can't use. Don't
  edit that file; pass `-c model='"gpt-6-astra"'` instead. Codex can't take a prompt together
  with `--uncommitted`. Reviews take 6–10 minutes and have hung for an hour when the laptop
  slept, so run them in the background. Don't kill other `codex` processes; they are the
  user's own sessions.
- Memory pressure: during the last session one trivial server test took 424 s and the Codex
  review was killed. A fresh boot should help; close other heavy apps before the full suite or
  a Codex review.
