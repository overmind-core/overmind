# Tracing and scoring

The Rust collector owns traces, live scores and signals in per-project DuckDB. Django keeps projects, capabilities, the eval matrix, offline `EvalScore` rows for dataset runs, and the billing ledger. Console and MCP read the collector.

## Span model

Span-only: there is no Trace table. A trace is the spans sharing a `trace_id`; the root has `parent_span_id IS NULL`. Timing is nanosecond integers. Wire identity is `overmind.capability.id` on the span. Live scores are `eval_scores` rows and `overmind.score` span events in the collector.

## Ingest

`POST /v1/traces` and `POST /api/v1/traces` on the collector accept OTLP protobuf or JSON. The Caddy edge sends those paths, and `/api.v1.*` Connect RPCs, to the collector. Python and TypeScript SDKs export OTLP/HTTP protobuf. Connector sync posts OTLP JSON through `otel_collector.ingest_spans`. Live scoring runs in `packages/server` `eval_worker` and records OpenRouter cost on `BillingTelemetry` with service `scoring`.

A served chat completion that carries its messages sends one `llm_call` span from `record_inference_call` (`service_name` `overmind.inference`) to the collector, which scores it. Decision calls, which have no chat transcript, stay on `InferenceCall` only. `overmind/<capability id>` binds the capability; otherwise the fine-tune's job capability does. A W3C `traceparent` makes the span a child of the caller's trace. The span carries the request and assistant turn when they fit, and `genai.time_to_first_token_seconds` when vLLM reported it. It carries no `genai.cost`, and `stamp_span_cost` leaves it so (`genai.provider` `overmind`): gateway billing stays on the container meter and the OpenRouter charge.

Span cost has one owner: `services/span_pricing.stamp_span_cost` runs on every OTLP and connector span before storage. A reported cost (any alias, coalesced to `genai.cost`) is kept; otherwise `genai-prices` prices it from model, tokens and cache reads. The SDK never prices. Gateway billing is separate on purpose: it charges what OpenRouter reports (`usage.cost`), with `model_catalog.estimate_cost` list prices as the fallback.

## Read surface

Console observability, MCP `query_traces`, dataset selection and connector import read `TraceService`. `GET /api/traces/` still exists for readers that have not moved. Live scores for a trace are `TraceService.ListTraceScores`.

## Live scoring

The collector eval worker scores from `EvalMatrix`. It records OpenRouter `usage.cost` on `BillingTelemetry` (`service=scoring`) and skips the tick when Stripe is configured and the owner cannot spend. `innermind/span_processor.py` scores offline dataset rows only. Offline dataset-row `EvalScore` rows stay in Django.

## Signals

The collector `SignalService` owns the catalog, subscriptions and events. The eval worker runs the detectors. MCP `list_signals`, `list_signal_events` and `set_signal_subscription` call that service. The Console Signals page is `/telemetry/signals`.

`health.py` reads collector capability health and failures for MCP `inspect_capability_health` and `query_failures`. `query_traces` reads `TraceService.ListTraces`.

## Jev decisions

`core/decisions.py` calls the registered Jev model with structured choice questions and validates complete probability distributions. A generative model (`EVAL_EXPLANATION`) only writes reasons for low scores. Eval matrix llm rows call Jev with no generative fallback: transient transport failures raise so the span retries; other `DecisionError`s become metric errors. Fixed classification and Workshop semantic services keep a generative fallback through `services/judging/decisions.py`. Jev confidence is not calibrated correctness. Jev is excluded from inference and chat-model pickers. `POST /api/v1/systemone` proxies a body synchronously to OpenRouter, or to a fine-tuned decision deployment's Modal worker; it has no request key or receipt.
