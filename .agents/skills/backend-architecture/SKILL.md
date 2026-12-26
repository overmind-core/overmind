---
name: backend-architecture
description: Map of the overbae backend — module layout, the patterns every subsystem shares, and reference files for background jobs, tracing and scoring, evaluation, capabilities and sync, auth and billing, training, serving and data-first workflows. Use when navigating an unfamiliar backend subsystem or wiring behavior across subsystems.
---

# overbae backend map

Single Django app `overbae`, project-scoped tenancy.

## Layout

- `api/` — DRF views and serializers, one module per surface (`eval_views.py`, `datasets.py`, `otlp.py`, `billing.py`, `mcp.py`, …). `views.py` and `serializers.py` are legacy monoliths; a new surface gets its own module. The global exception handler (`api/exception_handler.py`) flattens list errors to `{detail}`, adds `code`, maps `IntegrityError` to 409 `conflict`, and returns `{detail, code: internal_error, error_id}` for unhandled errors.
- `models/` — split by domain (`iam.py`, `capabilities.py`, `innermind.py`, `finetuning.py`, `datasets.py`, `dataset_pipeline.py`, `operations.py`, `billing.py`, …).
- `innermind/` — deterministic checks and their runner, evaluation runs, the Default eval set, instrumentation checks and health; the scoring itself is in the collector.
- `services/` — business logic. Largest subtrees: `datasets/` (Data Workshop; data-workshop skill), `mcp/` (mcp skill), `connectors/`, `sft_assets/` (training code baked into the Modal image), `codebase/`.
- `jobs.py`, `worker.py` — the job API and the process that runs it; `tasks/` — the jobs, roughly one module per feature.
- `modal/` — Modal app entrypoints (vLLM serving, SFT, native decision evaluation and serving) and `models.json`. Code shared by those workers and the API lives in the root `modal_shared/` package.
- `management/commands/` — `seed_jobs` (`references/jobs.md`), `grant_credits`.

## Patterns every subsystem follows

- **One domain service, three surfaces.** REST, MCP and the Console call the same service. Never copy business logic into a view or an MCP adapter.
- **Request keys.** An operation that starts work takes a project-scoped `request_key`. An identical retry returns the original record; a changed payload under the same key conflicts.
- **Durable admission.** Waiting work lives in PostgreSQL rows, and a locked dispatcher admits it with per-project fairness. Do not park waiting work as queued jobs.
- **Unknown provider outcomes are reconciled, never resubmitted.** Intent is journaled before a provider call; a lost acknowledgement becomes `submission_unknown` and is resolved from the saved call ID.
- **Measured, not invented.** Missing usage, progress, scores or telemetry stay unknown or null. Never fill a percentage, a zero score, an ETA or a cost from elapsed time or a guess.
- **Status writes use `.filter().update()`.** No Django signals fire; reload the row and wire side effects at the call site.
- **Model IDs**: platform models (judges, generation, Jev) live in `core/model_registry.py`; the training and serving catalog lives in `modal/models.json`, read through `modal/model_registry.py`. Jev decisions go through `core/decisions.py`.
- **Operator telemetry goes to New Relic.** `core/telemetry.py` annotates each request (`RequestTelemetry` middleware, MCP auth) and each job (`telemetry.job`) with its IDs and release, and its `LogContext` filter puts the same IDs and the New Relic trace on every JSON log line. An ERROR log is an alert card that names the project and user (`telemetry.affected`); a job names its project with `about`, and a job that comes back by itself is an ERROR only after `jobs.FAILED_LOOKS` failures in a row. Health checks are left out. `tests/test_operator_telemetry.py` runs the agent against a fake collector.
- **Modal code ships separately.** Changes under `overbae/modal/`, `modal_shared/` or `services/sft_assets/` reach running jobs only after `modal deploy`; training and serving pin immutable releases.

## Reference files

Read the one that matches the task:

| File                                                                   | Covers                                                                              |
| ---------------------------------------------------------------------- | ----------------------------------------------------------------------------------- |
| [references/jobs.md](references/jobs.md)                               | Jobs, queues, the worker, admission, deployment order                               |
| [references/tracing-and-scoring.md](references/tracing-and-scoring.md) | Span model, OTLP ingest, span cost, live scoring, signals, Jev                      |
| [references/evaluation.md](references/evaluation.md)                   | Evaluation runs, comparison, judges, context estimates, benchmark selection         |
| [references/capabilities.md](references/capabilities.md)               | The agent graph, scans, toml sync, Default eval set, provenance                     |
| [references/auth-and-billing.md](references/auth-and-billing.md)       | Clerk and local auth, guests, API keys, billing, Overwatch internal endpoints       |
| [references/training.md](references/training.md)                       | Preparation, launch, monitoring, transfer, native decision training                 |
| [references/serving.md](references/serving.md)                         | Deployments, shared-base LoRA, activation, inference requests, operational receipts |
| [references/data-first.md](references/data-first.md)                   | Training plans, partitions, native evaluation, experiments, performance runs        |
| [references/assistant.md](references/assistant.md)                     | The Console assistant's turn and tools, project workspaces, the dataset stream      |
| [references/experiments.md](references/experiments.md)                 | Research experiments, flows, research and Workshop agents, triggers, admission      |
