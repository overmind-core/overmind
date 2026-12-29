import { useQuery } from "@tanstack/react-query";

import apiClient from "@/client";
import type { Span, TraceDetail, TraceErrorDetails } from "@/openapi";

export function spanStatusLabel(statusCode: number): string {
  if (statusCode === 2) return "error";
  if (statusCode === 1) return "ok";
  return "unset";
}

export interface SpanEvent {
  name: string;
  attributes?: Record<string, unknown>;
  timeUnixNano?: number;
}

/** One eval matrix row's grade on a span, from `Span.eval_attributes.metrics`. */
export interface TraceScoreEntry {
  score: number | null;
  outcome: "scored" | "abstained" | "error";
  rationale: string;
}

export interface SpanRow {
  spanId: string;
  parentSpanId: string | null;
  name: string;
  scopeName: string;
  statusCode: number;
  statusMessage: string;
  errorDetails?: TraceErrorDetails | null;
  durationNano: number;
  startTimeUnixNano: number;
  endTimeUnixNano: number;
  spanAttributes: Record<string, unknown>;
  resourceAttributes?: Record<string, unknown>;
  inputAttribute: string | null;
  outputAttribute: string | null;
  inputs: unknown | null;
  outputs: unknown | null;
  events: SpanEvent[];
  policyOutcome: string | null;
  traceId: string;

  spanType: "llm_call" | "tool_call" | null;
  totalTokens: number | null;
  totalCost: number | null;
  model: string | null;

  // Bound at ingest from the SDK-stamped `overmind.capability.id` attribute.
  capability: string | null;
  capabilityName: string | null;

  // Keyed by matrix row name.
  traceScores: Record<string, TraceScoreEntry>;
  evalMetrics: unknown;
  evalScore: number | null;
  trajectoryScore: number | null;
  trajectory?: {
    score?: number | null;
    span_count?: number;
    passed?: boolean | null;
    metrics?: unknown;
    /** Why there is no score. */
    reason?: string;
  };
  evalIntent?: string;
}

function evalBlock(evalAttributes: unknown): Record<string, unknown> {
  return evalAttributes != null && typeof evalAttributes === "object"
    ? (evalAttributes as Record<string, unknown>)
    : {};
}

function finiteOrNull(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

function extractTraceScores(evalAttributes: unknown): Record<string, TraceScoreEntry> {
  const metrics = evalBlock(evalAttributes).metrics;
  if (metrics == null || typeof metrics !== "object") return {};
  const out: Record<string, TraceScoreEntry> = {};
  for (const [name, raw] of Object.entries(metrics as Record<string, unknown>)) {
    if (raw == null || typeof raw !== "object") continue;
    const m = raw as Record<string, unknown>;
    const error = typeof m.error === "string" ? m.error : "";
    const reason = typeof m.reason === "string" ? m.reason : "";
    out[name] = {
      outcome: error ? "error" : m.verdict === "abstain" ? "abstained" : "scored",
      rationale: error || reason,
      score: finiteOrNull(m.score),
    };
  }
  return out;
}

function extractTrajectoryScore(evalAttributes: unknown): number | null {
  const trajectory = evalBlock(evalAttributes).trajectory;
  return trajectory != null && typeof trajectory === "object"
    ? finiteOrNull((trajectory as Record<string, unknown>).score)
    : null;
}

function pickNumber(attrs: Record<string, unknown>, ...keys: string[]): number | null {
  for (const key of keys) {
    const value = attrs[key];
    if (value == null) continue;
    const n = typeof value === "string" ? Number(value) : (value as number);
    if (Number.isFinite(n)) return n;
  }
  return null;
}

// Precedence mirrors the backend's `services/trace_usage.py`.
export function pickModel(attrs: Record<string, unknown>): string | null {
  for (const key of [
    "genai.model",
    "gen_ai.request.model",
    "gen_ai.response.model",
    "genai.response.model",
    "llm.model",
    "model",
  ]) {
    const value = attrs[key];
    if (typeof value === "string" && value.trim()) return value.trim();
  }
  return null;
}

function pickSpanType(attrs: Record<string, unknown>, scopeName: string): SpanRow["spanType"] {
  const explicit = attrs["overmind.span.type"];
  if (explicit === "llm_call" || explicit === "tool_call") return explicit;
  if (explicit === "llm") return "llm_call";
  if (explicit === "tool") return "tool_call";
  // Heuristic fallbacks aligned with backend classify_span_type.
  if (attrs["genai.model"] || attrs["llm.model"] || attrs["gen_ai.system"]) return "llm_call";
  if (attrs["tool.name"] || scopeName === "mcp" || scopeName === "shell") return "tool_call";
  return null;
}

const transformSpan = (span: Span): SpanRow => {
  const attrs = { ...((span.attributes ?? {}) as Record<string, unknown>) };

  const startNano = span.startTimeNs ?? 0;
  const endNano = span.endTimeNs ?? 0;
  const durationNano = span.durationNs ?? Math.max(0, endNano - startNano);
  const scopeName = span.scopeName || span.operation || "";

  const promptTokens = pickNumber(attrs, "genai.prompt_tokens", "genai.usage.prompt_tokens");
  const completionTokens = pickNumber(
    attrs,
    "genai.completion_tokens",
    "genai.usage.completion_tokens"
  );
  const reportedTotalTokens = pickNumber(
    attrs,
    "genai.total_tokens",
    "genai.usage.total_tokens",
    "llm.usage.total_tokens",
    "gen_ai.usage.total_tokens"
  );

  const resourceAttrs = (span.resourceAttrs ?? {}) as Record<string, unknown>;
  const capabilityName =
    (attrs["overmind.capability.name"] as string | undefined) ??
    (resourceAttrs["overmind.capability.name"] as string | undefined) ??
    null;

  return {
    capability: span.capability ?? null,
    capabilityName,
    durationNano,
    endTimeUnixNano: endNano,
    errorDetails: span.errorDetails,
    evalIntent:
      typeof evalBlock(span.evalAttributes).intent === "string"
        ? (evalBlock(span.evalAttributes).intent as string)
        : undefined,
    evalMetrics: evalBlock(span.evalAttributes).metrics ?? null,
    evalScore: finiteOrNull(evalBlock(span.evalAttributes).score),
    events: Array.isArray(span.events)
      ? span.events.map((event: SpanEvent & { time_unix_nano?: number }) => ({
          ...event,
          timeUnixNano: event.time_unix_nano ?? event.timeUnixNano,
        }))
      : [],
    inputAttribute: span.inputAttribute,
    inputs: span.inputAttribute ? (attrs[span.inputAttribute] ?? null) : null,
    model: pickModel(attrs),
    name: span.name ?? "",
    outputAttribute: span.outputAttribute,
    outputs: span.outputAttribute ? (attrs[span.outputAttribute] ?? null) : null,
    parentSpanId: span.parentSpanId || null,
    policyOutcome: (attrs.policy_outcome as string) ?? null,
    resourceAttributes: resourceAttrs,
    scopeName,
    spanAttributes: attrs,
    spanId: span.spanId,
    spanType: pickSpanType(attrs, scopeName),
    startTimeUnixNano: startNano,
    statusCode: span.statusCode ?? 0,
    statusMessage: span.statusMessage ?? "",
    totalCost: pickNumber(
      attrs,
      "genai.cost",
      "overmind.cost",
      "llm.usage.total_cost",
      "cost",
      "response_cost",
      "gen_ai.usage.cost"
    ),
    totalTokens:
      reportedTotalTokens ??
      (promptTokens != null && completionTokens != null ? promptTokens + completionTokens : null),
    traceId: span.traceId ?? "",
    traceScores: extractTraceScores(span.evalAttributes),
    trajectory: evalBlock(span.evalAttributes).trajectory as SpanRow["trajectory"],
    trajectoryScore: extractTrajectoryScore(span.evalAttributes),
  };
};

export type TraceStatus = "completed" | "live" | "interrupted";

export interface TraceRow {
  readonly traceId: string;
  readonly spanId: string;
  readonly parentSpanId: string | null;
  traceStatus?: TraceStatus;
  project?: string | null;
  capability?: string | null;
  capabilityName?: string | null;
  traceGroup?: string;
  applicationName?: string;
  operation?: string;
  serviceName?: string;
  spanType?: string;
  statusCode?: number;
  statusMessage?: string;
  durationNs?: number;
  totalTokens?: number | null;
  totalCost?: number | null;
  model?: string | null;
  score?: number;
  evaluations?: number;
  error?: string | null;
  source?: string;
  readonly createdAt: string;
  readonly startTimeNs: number;
}

export interface TracesListParams {
  project_id: string;
  page?: number;
  pageSize?: number;
  search?: string;
  ordering?: string;
  filters?: Record<string, string | undefined>;
  enabled?: boolean;
}

export interface TracesListRequest {
  page?: number;
  pageSize?: number;
  ordering?: string;
  search?: string;
  allSpans?: boolean;
  capability?: string;
  unbound?: boolean;
  traceId?: string;
  spanId?: string;
  signalEvent?: string;
  session?: string;
  spanType?: string;
  statusCode?: number;
  name?: string;
  model?: string;
  hasModel?: boolean;
  operation?: string;
  serviceName?: string;
  minDurationMs?: number;
  maxDurationMs?: number;
  durationNsGte?: number;
  durationNsLte?: number;
  totalTokensGte?: number;
  totalTokensLte?: number;
  totalCostGte?: number;
  totalCostLte?: number;
  hasError?: boolean;
  receivedAtGte?: Date;
  receivedAtLte?: Date;
  startTimeNsGte?: number;
  startTimeNsLte?: number;
}

/** Filter value for spans ingest left unbound to any capability. */
export const UNBOUND_CAPABILITY = "__unbound__";

export type TraceRef = { id: string; capabilityId?: string | null };

export function buildTracesListRequest(params: {
  page: number;
  pageSize?: number;
  search?: string;
  ordering?: string;
  filters: Record<string, string>;
}): TracesListRequest {
  const { page, pageSize, search, ordering, filters } = params;
  const request: TracesListRequest = {
    ordering,
    page,
    pageSize,
    search,
  };
  if (filters.all_spans) request.allSpans = filters.all_spans === "true";
  if (filters.capability === UNBOUND_CAPABILITY) request.unbound = true;
  else if (filters.capability) request.capability = filters.capability;
  if (filters.trace_id) request.traceId = filters.trace_id;
  if (filters.signal_event) request.signalEvent = filters.signal_event;
  if (filters.session) request.session = filters.session;
  if (filters.span_type) request.spanType = filters.span_type;
  if (filters.status_code) request.statusCode = Number(filters.status_code);
  if (filters.name) request.name = filters.name;
  if (filters.model) request.model = filters.model;
  if (filters.has_model) request.hasModel = filters.has_model === "true";
  const operation = filters.operation__icontains ?? filters.operation;
  if (operation) request.operation = operation;
  const serviceName = filters.service_name__icontains ?? filters.service_name;
  if (serviceName) request.serviceName = serviceName;
  if (filters.min_duration_ms) request.minDurationMs = Number(filters.min_duration_ms);
  if (filters.max_duration_ms) request.maxDurationMs = Number(filters.max_duration_ms);
  if (filters.total_tokens__gte) request.totalTokensGte = Number(filters.total_tokens__gte);
  if (filters.total_tokens__lte) request.totalTokensLte = Number(filters.total_tokens__lte);
  if (filters.total_cost__gte) request.totalCostGte = Number(filters.total_cost__gte);
  if (filters.total_cost__lte) request.totalCostLte = Number(filters.total_cost__lte);
  if (filters.has_error) request.hasError = filters.has_error === "true";
  if (filters.received_at__gte) request.receivedAtGte = new Date(filters.received_at__gte);
  if (filters.received_at__lte) request.receivedAtLte = new Date(filters.received_at__lte);
  if (filters.start_time_ns__gte) request.startTimeNsGte = Number(filters.start_time_ns__gte);
  if (filters.start_time_ns__lte) request.startTimeNsLte = Number(filters.start_time_ns__lte);
  return request;
}

export type TraceDetailView = TraceDetail & { transformedSpans: SpanRow[] };

async function fetchTraceDetail(traceId: string, projectId: string): Promise<TraceDetailView> {
  const data = await apiClient.traces.tracesRetrieve(
    { traceId },
    { headers: { "X-Project-Id": projectId } }
  );
  return { ...data, transformedSpans: (data.spans ?? []).map(transformSpan) };
}

// A live trace refetches until the root span arrives or the settle window passes.
const LIVE_TRACE_POLL_MS = 4_000;

export function useTraceDetail(
  traceId: string | undefined,
  projectId: string | undefined,
  retainPreviousData = false
) {
  return useQuery({
    enabled: !!traceId && !!projectId,
    placeholderData: (previous, query) =>
      retainPreviousData && query?.queryKey[2] === projectId ? previous : undefined,
    queryFn: () => fetchTraceDetail(traceId!, projectId!),
    queryKey: ["trace", traceId, projectId],
    refetchInterval: (query) =>
      query.state.data?.traceStatus === "live" ? LIVE_TRACE_POLL_MS : false,
  });
}
