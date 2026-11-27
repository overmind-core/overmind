# Overmind Tracing

## Setup (any OpenTelemetry SDK)
- **Endpoints (OTLP/HTTP):** `POST /v1/traces`, `POST /v1/metrics`, `POST /v1/logs` (also `/api/v1/*`)
- **Format:** `application/x-protobuf` or `application/json`, optional `Content-Encoding: gzip`
- **Env config:**
  - `OTEL_EXPORTER_OTLP_ENDPOINT=https://overmind-otel-bench.fly.dev`
  - `OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf`
  - `OTEL_EXPORTER_OTLP_HEADERS="Authorization=Bearer om_live_..."` (or `X-Overmind-Api-Key=om_live_...`)
- **Rules:**
  - Omit unknown numbers (tokens, cost) — never zero-fill
  - JSON-encode structured values (messages, tool args/results, expectations)
  - Extra attributes are kept verbatim

## Projects, Auth & Routing
- **Per-project isolation:** every project has a 26-char Crockford Base32 ULID (`PROJECT_ULID`) and its own unified DuckDB database (`<DATA_DIR>/projects/<PROJECT_ULID>.duckdb`) holding spans, traces, metrics, logs, evals, signals, and execution graph (control-plane metadata lives in `<DATA_DIR>/controlplane.sqlite`)
- **Ingest auth & project routing (in precedence order):**
  - **Project API key (recommended):** `Authorization: Bearer om_live_...` or `X-Overmind-Api-Key: om_live_...` — routes authoritatively to the key's project; requires `ingest` scope for OTLP and `read` scope for ConnectRPC (`admin` satisfies both)
  - **Project header:** `X-Project-Id: <PROJECT_ULID>` — for dev mode (`AUTH_REQUIRED=0`) or ConnectRPC UI/API queries (paired with `Authorization: Bearer om_sess_...` when `AUTH_REQUIRED=1`)
  - **Default fallback:** routes to the bootstrapped `default` project when `AUTH_REQUIRED=0` (returns `401` when `AUTH_REQUIRED=1`)
- **Control-plane endpoints (`/api/controlplane/*`):**
  - **Projects:** `POST /api/controlplane/projects` (`{"name", "slug"?}`) and `GET /api/controlplane/projects` (returns 26-char ULID `id` and `default_project_id`)
  - **Project API keys:** `POST /api/controlplane/projects/{project_id}/api-keys` (`{"name", "scopes"?: ["ingest"|"read"|"admin"]}`, defaults to `["ingest", "read"]`, returns `raw_key` once), `GET .../api-keys`, `DELETE .../api-keys/{key_id}`
  - **Sessions (when `AUTH_REQUIRED=1`):** `POST /api/controlplane/auth/register` or `POST /api/controlplane/auth/login` → `Authorization: Bearer om_sess_...` (`GET /api/controlplane/auth/me` reports `auth_required` and `default_project_id`)

## Resource Attributes
- `service.name` — agent/service name (used for filtering)
- `service.version` — optional build/release version
- `deployment.environment.name` — `development`, `staging`, `production` (aliases: `deployment.environment`, `langfuse.environment`)

## Standard AI Attributes (`gen_ai.*`)
- **Model & provider:** `gen_ai.operation.name`, `gen_ai.provider.name`, `gen_ai.request.model`, `gen_ai.response.model` (response wins for display)
- **Tokens:** `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens`, `gen_ai.usage.total_tokens` (auto-summed if omitted), `gen_ai.usage.cache_read.input_tokens` (separate from total)
- **Params:** `gen_ai.request.temperature`, `gen_ai.request.max_tokens`, `gen_ai.request.top_p`, `gen_ai.response.finish_reasons`, `gen_ai.response.id`
- **Messages:** `gen_ai.input.messages`, `gen_ai.output.messages` (JSON array of `{role, content}`)
- **Tools:** `gen_ai.tool.name`, `gen_ai.tool.call.id`, `gen_ai.tool.call.arguments`, `gen_ai.tool.call.result`
- **Sessions & errors:** `gen_ai.conversation.id`, `enduser.id`, `error.type` (+ OTel error status & `exception` span events)
- **Auto-normalized frameworks:** OpenTelemetry GenAI, Langfuse (`langfuse.*`), LangChain / OpenInference (`openinference.*`, `llm.*`, `input.value`/`output.value`), OpenLLMetry / Traceloop (`traceloop.*`, `gen_ai.prompt.0.*`), PostHog (`$ai_*`), Vercel AI SDK (`ai.*`), OpenRouter (`gen_ai.usage.total_cost`, `span.type`)

## Overmind Attributes (`overmind.*`)
- `overmind.input` — canonical input on any span (fallbacks: `gen_ai.input`, `span.input`, `llm.input`, `input.value`, `input`/`inputs`, `<provider>.input`)
- `overmind.output` — canonical output on any span (fallbacks: `gen_ai.output`, `span.output`, `llm.output`, `output.value`, `output`/`outputs`, `<provider>.output`)
- `overmind.span.type` — `agent` | `llm` | `tool` | `retrieval` | `workflow` (inferred from `gen_ai.operation.name` if omitted)
- `overmind.cost` — USD cost for the span, rolled up per trace (fallbacks: `gen_ai.usage.total_cost`, `gen_ai.usage.cost`, `genai.cost`, `$ai_total_cost_usd`, `cost`)
- `overmind.expectations` — JSON array of typed checks: `[{"type": "contains"|"regex"|"schema"|"llm"|"trajectory", "value": ..., "id"?: str, "scope"?: "span"|"trace"|"conversation", "gate"?: bool}]`
- `overmind.score.<name>` (or span event `overmind.score`) — eval/judge score (`number | bool | {"value", "reason"?}`)
- `overmind.feedback.<name>` (or span event `overmind.feedback`) — human feedback (`string | bool | number | {"value", "comment"?}`)

## Precedence
- `overmind.*` → `gen_ai.*` → framework aliases (`genai.*`, `llm.*`, `langfuse.*`, `$ai_*`, `ai.*`, `traceloop.*`) → bare keys (`input`/`output`/`cost`/`model`) → `<provider>.input` / `<provider>.output`
- First non-null, non-empty value wins
