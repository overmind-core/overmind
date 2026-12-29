# Tracing and scoring

The Rust collector owns traces, sessions, live scores and signals, and it is the one scoring engine. Any number of collectors serve the same projects: they keep nothing of their own. Django keeps projects, capabilities, the eval matrix, `EvalScore` rows for dataset runs, and the billing ledger. The Console calls the collector directly; Django and MCP read it through `services/otel_collector.py`, which returns `services/spans.Span` dataclasses.

## Span model

A trace is the spans sharing a `trace_id`; the root has `parent_span_id IS NULL`. Timing is nanosecond integers. Wire identity is `overmind.capability.id` on the span. A session is the traces that share a conversation ID (`trace-types` `span_session`). The collector alone decides a span's type (`trace-types` `classify_span_type`) and sends it as `span_type`.

## From an export to a score

1. **Inbox.** `POST /v1/traces` and `POST /api/v1/traces` accept OTLP protobuf or JSON (`packages/server/src/ingest.rs`). An export is one row of `overbae_telemetryinbox`, and its sender gets an answer once that row is committed. With 4 GB waiting, senders get a 503 with `Retry-After`. Sizes count every item with the attributes of its resource, as it is stored; an export over 256 MB is refused.
1. **Loader.** Every collector runs `loader.rs`, and one has the turn (`overbae_telemetryturn`, 15 seconds, renewed). It takes all waiting rows in the order of their IDs and writes them to the store in one commit, at most two a second. The commit also notes the row IDs in the one-row table `loads`; then the rows are deleted. After a crash between the two, the next loader finds the IDs there and only deletes. Two writers at once are harmless: both change `loads`, so the second commit fails and is tried again.
1. **Store.** DuckLake: Parquet files under `TELEMETRY_LOCATION` (default `$DATA_DIR/telemetry`) that never change, and the list of them in the Postgres schema `telemetry`. `packages/otel/src/lake.rs` has the tables, `load.rs` writes them and `read/` reads them. Every load makes a file in each table, so between two loads the loader makes one file of eight of about the same size (`maintain.rs`). For `bodies` the size is the text inside: conversations repeat their history, so a small file can fill the memory. DuckLake's own merge takes no file with a deleted row, and fills up large files once a day, except those of `bodies`. A file that the list no longer names stays for 7 days, for a backup of Postgres that still names it.
1. **Work.** The loader notes each changed trace (to score) and each changed group (for signals) in `overbae_tracework`. Workers in every collector (`worker.rs`) claim due rows and hold them for 3 minutes at a time, so the work of a dead collector comes back by itself. While others wait, a project gets at most a quarter of a collector's places. A change brings waiting work forward, and work that somebody holds is due again at once when it ends.

Everything that changes stored telemetry goes through the inbox, in order: scores, and a connector's requests to delete its spans or to name their capabilities again. Never write to the store from anywhere else.

An export answers with `x-overmind-receipt`. A read with that value in `x-overmind-after` waits until the export is stored; `otel_collector.wait_until_stored` does that. Without it a trace is readable about a second after it arrives.

When a load fails, fewer rows go together until the bad one is alone. A row that fails alone five times, or ends the collector five times, is set aside with its error, and logs one ERROR. Before it blames a row, the loader checks that the store can write a file at all, so a full disk costs no export. A collector that takes the turn starts with one row for the same reason.

## The tables of the store

`spans` has the short columns of every span and `bodies` its texts. `traces` has one row per trace, made by the loader from all spans of the trace, stored and new, so a span that arrives twice counts once. `sessions` has one row per conversation, made the same way from all its traces and their scores. `scores` is append-only: the latest row of a span, or of a trace (`span_id` is NULL), counts, and `reason` says why there is no score. No table is partitioned. Files are sorted by project, and newest first.

- Look a trace up in `traces` first. Its `first_ns` and `last_ns` bound every other read, written into the SQL as numbers: DuckLake chooses the files before the query runs.
- Find traces by `trace_key` and sessions by `session_key`, 64-bit hashes of their IDs, and then compare the ID too. A value that a trace has several of is a text with a line feed around each (`models`, `capabilities`).
- A value that a query filters or groups by is a column that `load.rs` fills. No query reads an attribute out of `bodies`.
- The store has no indexes and no unique keys. `load.rs` finds the copy that a span replaces.
- A connector reads the same window again and again, and its next look can give a span another trace ID. So its span is known by credential and span ID, and a copy replaces the stored one only with a higher `connector.version`, or when it completes `connector.incomplete_ancestry`. Every other span is replaced by its latest copy.
- A connector's relabel goes in several commits, each with as much text as fits in the memory.

## Files of earlier releases

`old_files.rs` moves the DuckDB file that each project had (`$DATA_DIR/projects`) into the store, one step after each load, and only reads it. The last 7 days of every project and all its signals come first (`TraceMove.recent_at`), then the rest of the projects that somebody opened, then small ones. The first reads of a project wait up to 5 seconds for its last days; no read gets a 503. Until `moved_at`, requests that count or change all of a project do (`needs_all` in `lib.rs`), and until `recent_at` the scorer and the signaler put its work back.

At the end both sides are compared (`TraceMove.report`). A difference, or 8 failures in a row, is one ERROR and stays in `TraceMove.error`. Such a project is open with what the store has, except for removals, and the next start of a collector tries its file again. The release after this one deletes the module, `TraceMove` and the files.

## Ingest

The Caddy edge sends the OTLP paths and `/api.v1.*` Connect RPCs to the collector. Python and TypeScript SDKs export OTLP/HTTP protobuf. Connector sync posts OTLP JSON through `otel_collector.ingest_spans`.

A served chat completion that carries its messages sends one `llm_call` span from `record_inference_call` (`service_name` `overmind.inference`) to the collector, which scores it. Decision calls, which have no chat transcript, stay on `InferenceCall` only. `overmind/<capability id>` binds the capability; otherwise the fine-tune's job capability does. A W3C `traceparent` makes the span a child of the caller's trace. The span carries the request and assistant turn when they fit, and `genai.time_to_first_token_seconds` when vLLM reported it. It carries no `genai.cost`, and `stamp_span_cost` leaves it so (`genai.provider` `overmind`): gateway billing stays on the container meter and the OpenRouter charge.

Span cost has one owner: `services/span_pricing.stamp_span_cost` runs on every span that Django sends (connectors, served models) before storage and on every span it reads. A reported cost (any alias, coalesced to `genai.cost`) is kept; otherwise `genai-prices` prices it from model, tokens and cache reads. The SDK never prices. Gateway billing is separate on purpose: it charges what OpenRouter reports (`usage.cost`), with `model_catalog.estimate_cost` list prices as the fallback.

## Read surface

Console observability, MCP `query_traces`, dataset selection and connector import read `TraceService`. `ListTraces` returns `SpanSummary` rows and never reads a prompt or an output; `ReadSpans` returns whole spans with their scores for up to 500 trace or span IDs and stops at 16 MB, so ask again with the IDs after `ids_read`. `otel_collector.iter_traces` does that and holds one answer at a time. `GET /api/traces/{trace_id}/` returns one trace with its receipt (`services/trace_usage.py` counts a call once, however many spans report it). Live scores for a trace are `TraceService.ListTraceScores`. `ListCapabilityActivity` and `GetCapabilityUsage` answer what a capability's traces show.

The collector writes each project's spans and traces per day to `TraceDay` in Postgres once a minute, so Overwatch reports never read the store. The `note_first_traces` clock job turns a project's first day into its "Received first trace" activity.

## Live scoring

Every collector scores (`packages/server/src/scorer.rs`) by the project's eval matrix. A trace is due 10 seconds after its last span arrived, and 5 minutes after its first change at the latest. `packages/evals/src/trace.rs` judges it: each span whose evidence (`fingerprint`) has no final result yet, then the trace as a whole, once its root is there or 10 minutes have passed.

- Every trace ends with a score or a `reason`. The Console and MCP (`unscored_reason`) show the reason, and that a trace still waits.
- A judge that does not answer, or refuses the platform's account, is asked three times, over about five minutes. Spans that arrive meanwhile use up no attempt. The answers so far stay with the work, so no call is paid twice; the work ends when the store holds the scores.
- `usage.cost` of each answer goes to `BillingTelemetry` (`service=scoring`) before the answer is used. A project that cannot spend gets that as the reason, and its traces are looked at every hour for 7 days.
- A trace that ended more than 7 days before it arrived (`otel::read::SCORED_DAYS`) is history that a connector brings, and gets no score.
- `path_judge` asks about the steps of a run, in the order they finished. With fewer than two recorded steps it abstains. It has no weight in the trace's score.

A shipped check runs natively in Rust while its script is unchanged apart from the values of its parameters; any other script runs in `innermind/checks/runner.py`, an isolated Python process with no new files, sockets or processes, 512 MB and 5 s of CPU. `packages/evals/src/script.rs` embeds that file, and Django imports its `audit` to validate a script on save.

`EvalService` takes only a service token (`token_type: service`). `ScoreOutput` scores one dataset row: an identical retry, at any collector, joins the running scoring or returns its result and charges. They are rows of `overbae_tracework` (kind `output`) that go after 15 minutes.

## Signals

Every collector also looks for signals (`packages/server/src/signaler.rs`, rules in `packages/signals`), in a whole session or in a trace without one, 5 seconds after its last span and at least once a minute. Subscriptions and events are Postgres rows (`SignalSetting`, `TraceSignal`), and an event has one row per `dedupe_key`. A changed subscription has every group of the last 30 days judged again. MCP `list_signals`, `list_signal_events` and `set_signal_subscription` call the collector's `SignalService`. The Console shows them on Reporting (`/telemetry/reporting`).

`health.py` reads collector capability health and failures for MCP `inspect_capability_health` and `query_failures`. `query_traces` reads `TraceService.ListTraces`.

## Jev decisions

`core/decisions.py` calls the registered Jev model with structured choice questions and validates complete probability distributions. A generative model (`EVAL_EXPLANATION`) only writes reasons for low scores. Eval matrix llm rows call Jev with no generative fallback: transient transport failures raise so the span retries; other `DecisionError`s become metric errors. Fixed classification and Workshop semantic services keep a generative fallback through `services/judging/decisions.py`. Jev confidence is not calibrated correctness. Jev is excluded from inference and chat-model pickers. `POST /api/v1/systemone` proxies a body synchronously to OpenRouter, or to a fine-tuned decision deployment's Modal worker; it has no request key or receipt.
