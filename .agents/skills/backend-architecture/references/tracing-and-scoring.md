# Tracing and scoring

The Rust collector owns traces, sessions, live scores and signals in per-project DuckDB, and it is the one scoring engine. Django keeps projects, capabilities, the eval matrix, `EvalScore` rows for dataset runs, and the billing ledger. The Console calls the collector directly; Django and MCP read it through `services/otel_collector.py`, which returns `services/spans.Span` dataclasses.

## Span model

Span-only: there is no Trace table. A trace is the spans sharing a `trace_id`; the root has `parent_span_id IS NULL`. Timing is nanosecond integers. Wire identity is `overmind.capability.id` on the span. Live scores are `eval_scores` rows and `overmind.score` span events in the collector. A session is the spans that share a `gen_ai.conversation.id`; that ID names it. The collector alone decides a span's type (`trace-types` `classify_span_type`) and sends it as `span_type`.

## Ingest

`POST /v1/traces` and `POST /api/v1/traces` on the collector accept OTLP protobuf or JSON. The Caddy edge sends those paths, and `/api.v1.*` Connect RPCs, to the collector. Python and TypeScript SDKs export OTLP/HTTP protobuf. Connector sync posts OTLP JSON through `otel_collector.ingest_spans`. The collector keeps a stored connector span unless the new copy has a higher `connector.version` or completes `connector.incomplete_ancestry`; every other span is replaced by its latest copy. A synchronous export answers with `x-overmind-spans-created`. Live scoring runs in `packages/server` `eval_worker` and records OpenRouter cost on `BillingTelemetry` with service `scoring`.

A served chat completion that carries its messages sends one `llm_call` span from `record_inference_call` (`service_name` `overmind.inference`) to the collector, which scores it. Decision calls, which have no chat transcript, stay on `InferenceCall` only. `overmind/<capability id>` binds the capability; otherwise the fine-tune's job capability does. A W3C `traceparent` makes the span a child of the caller's trace. The span carries the request and assistant turn when they fit, and `genai.time_to_first_token_seconds` when vLLM reported it. It carries no `genai.cost`, and `stamp_span_cost` leaves it so (`genai.provider` `overmind`): gateway billing stays on the container meter and the OpenRouter charge.

Span cost has one owner: `services/span_pricing.stamp_span_cost` runs on every span that Django sends (connectors, served models) before storage and on every span it reads. A reported cost (any alias, coalesced to `genai.cost`) is kept; otherwise `genai-prices` prices it from model, tokens and cache reads. The SDK never prices. Gateway billing is separate on purpose: it charges what OpenRouter reports (`usage.cost`), with `model_catalog.estimate_cost` list prices as the fallback.

## Memory and change tracking

The collector keeps any project within its memory (`packages/server/src/memory.rs`). Half of the process's memory goes to the project databases in equal shares, which also sets how many stay open. A worker never loads a project's spans together: `SpanSource::for_each_span` hands them over one at a time, and signal rules are `Detector`s that keep counts, IDs and ten excerpts.

Every write gives its spans a `change_seq`. The signal runner and the graph builder each save how far they read, so opening a project starts no scan. A changed signal setting judges the whole window again in the background, after new spans. Bump `change_seq` in any new code that updates stored spans.

A query over many spans reads the columns `capability_id`, `conversation_id` and `labels`, never `attributes`. DuckDB unpacks 2,048 rows of a column together, so no row may hold a long text: `texts.rs` stores it in 16 KB parts in the `texts` table. The row of a long object keeps at most 8 KB of short values and names the rest under `$rest`; a key that a query reads must be in `QUERIED` (`trace-types/src/source.rs`). A score's intent, which is the agent's whole input, goes there too. Write spans, events, logs and intents through `TextWriter`, and pass what you read through `restore_spans`, `restore_events`, `restore_logs` or `restore_plain` in the same transaction.

`check_scores` holds the number each check gave a span. A read over many scores uses it, never `eval_scores.metrics`, which carries every reason. Write both together.

A database from before the current layout (`layout` table) gets new tables when it opens, and `move_old_rows` moves its rows over in the background, newest first, with the projects taking turns. Until then its older traces and scores are missing, and its signals, graph, scores and day counts wait. Reading an old block needs memory for its 2,048 rows, which the move borrows.

DuckDB stops a database for good when a checkpoint fails after a commit. `close_failed` closes such a database, and the next use opens it again with what it had committed.

Each project file has one writer. A project belongs to one of 64 slots (`packages/server/src/shards.rs`), and collector `i` of `COLLECTOR_COUNT` (default 1) holds the Postgres locks of the slots it owns, all in one session, before it opens a file; a request for another collector's project is passed on to its owner. `WriterLease` takes over from a holder that has been silent for 30 seconds, because RDS Proxy can keep a dead task's session, and its lock, for minutes.

## Read surface

Console observability, MCP `query_traces`, dataset selection and connector import read `TraceService`. `ListTraces` returns `SpanSummary` rows and never reads a prompt or an output; `ReadSpans` returns whole spans with their scores for up to 500 trace or span IDs and stops at 16 MB, so ask again with the IDs after `ids_read`. `otel_collector.iter_traces` does that and holds one answer at a time. `GET /api/traces/{trace_id}/` returns one trace with its receipt (`services/trace_usage.py` counts a call once, however many spans report it). Live scores for a trace are `TraceService.ListTraceScores`. `ListCapabilityActivity` and `GetCapabilityUsage` answer what a capability's traces show.

The collector writes each project's spans and traces per day to `TraceDay` in Postgres once a minute, so Overwatch reports never open trace databases. The `note_first_traces` clock job turns a project's first day into its "Received first trace" activity.

## Old traces in Postgres

Releases before the collector kept traces in `overbae_span`. While that table exists, the collector copies what each project's database lacks at every start (`packages/server/src/backfill.rs`), reads every span ID and score back, and writes a receipt to `overbae_spanbackfill`. `manage.py drop_postgres_traces` compares the receipts with the tables; `--drop` drops them, and refuses while one span is missing.

## Live scoring

The collector eval worker scores from `EvalMatrix`. It records OpenRouter `usage.cost` on `BillingTelemetry` (`service=scoring`) and skips the tick when Stripe is configured and the owner cannot spend.

A shipped check runs natively in Rust while its script is unchanged apart from the values of its parameters; any other script runs in `innermind/checks/runner.py`, an isolated Python process with no new files, sockets or processes, 512 MB and 5 s of CPU. `packages/evals/src/script.rs` embeds that file, and Django imports its `audit` to validate a script on save.

`EvalService` takes only a service token (`token_type: service`). `ScoreOutput` scores one dataset row: an identical retry joins the running scoring or returns its result and charges. `ImportHistory` keeps scores and signal events made elsewhere; a span scored before it arrives is not scored again.

## Signals

The collector `SignalService` owns the catalog, subscriptions and events. A background worker runs the detectors. MCP `list_signals`, `list_signal_events` and `set_signal_subscription` call that service. The Console Signals page is `/telemetry/signals`.

`health.py` reads collector capability health and failures for MCP `inspect_capability_health` and `query_failures`. `query_traces` reads `TraceService.ListTraces`.

## Jev decisions

`core/decisions.py` calls the registered Jev model with structured choice questions and validates complete probability distributions. A generative model (`EVAL_EXPLANATION`) only writes reasons for low scores. Eval matrix llm rows call Jev with no generative fallback: transient transport failures raise so the span retries; other `DecisionError`s become metric errors. Fixed classification and Workshop semantic services keep a generative fallback through `services/judging/decisions.py`. Jev confidence is not calibrated correctness. Jev is excluded from inference and chat-model pickers. `POST /api/v1/systemone` proxies a body synchronously to OpenRouter, or to a fine-tuned decision deployment's Modal worker; it has no request key or receipt.
