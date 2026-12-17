import { useQuery } from "@tanstack/react-query";

import type { TraceRow, TraceStatus, TracesListParams } from "@/hooks/use-traces";
import { buildTracesListRequest, pickModel, spanRowFromCollector } from "@/hooks/use-traces";
import { signalClient, traceClient } from "@/lib/otel-rpc/connect";
import { structJson } from "@/lib/otel-rpc/format";
import {
  type SpanRow as CollectorSpanRow,
  type ListTracesRequest,
  OrderField,
} from "@/lib/otel-rpc/gen/v1/trace_pb";
import type { TracesListRequest, TraceUsage } from "@/openapi";

const ORDER_FIELDS: Record<string, OrderField> = {
  duration_ns: OrderField.DURATION,
  model: OrderField.MODEL,
  name: OrderField.NAME,
  service_name: OrderField.SERVICE_NAME,
  start_time_ns: OrderField.START_TIME,
  status_code: OrderField.STATUS_CODE,
  total_cost: OrderField.TOTAL_COST,
  total_tokens: OrderField.TOTAL_TOKENS,
};

function asBigInt(value: number | undefined): bigint | undefined {
  if (value == null || !Number.isFinite(value)) return undefined;
  return BigInt(Math.trunc(value));
}

function asNumber(value: bigint | number | undefined): number | null {
  if (value == null) return null;
  const number = typeof value === "bigint" ? Number(value) : value;
  return Number.isFinite(number) ? number : null;
}

export function collectorListRequest(request: TracesListRequest): ListTracesRequest {
  const ordering = request.ordering ?? "-start_time_ns";
  const ascending = !ordering.startsWith("-");
  const field = ordering.replace(/^-/, "");
  const page = request.page ?? 1;
  const pageSize = request.pageSize ?? 25;
  const offset = (page - 1) * pageSize;
  const list: ListTracesRequest = {
    $typeName: "api.v1.ListTracesRequest",
    allSpans: request.allSpans ?? false,
    ascending,
    capabilityId: request.capability ?? "",
    conversationId: request.session ?? "",
    model: request.model ?? "",
    nameContains: request.name || request.search || request.operation || "",
    orderBy: ORDER_FIELDS[field] ?? OrderField.START_TIME,
    pageSize,
    pageToken: offset > 0 ? String(offset) : "",
    serviceNames: request.serviceName ? [request.serviceName] : [],
    signalType: "",
    spanId: request.spanId ?? "",
    spanType: request.spanType === "llm_call" ? "" : (request.spanType ?? ""),
    traceId: request.traceId ?? "",
    traceIds: [],
    unboundOnly: request.unbound ?? false,
    workloadIdentityOnly: false,
  };
  if (request.hasError != null) list.hasError = request.hasError;
  if (request.hasModel != null) list.hasModel = request.hasModel;
  else if (request.spanType === "llm_call") list.hasModel = true;
  if (request.statusCode != null) list.statusCode = request.statusCode;
  const durationGte = request.durationNsGte ?? msToNs(request.minDurationMs);
  const durationLte = request.durationNsLte ?? msToNs(request.maxDurationMs);
  if (durationGte != null) list.durationNsGte = asBigInt(durationGte);
  if (durationLte != null) list.durationNsLte = asBigInt(durationLte);
  const startTimeGte = request.startTimeNsGte;
  const startTimeLte = request.startTimeNsLte;
  if (request.receivedAtGte) list.receivedAtMsGte = asBigInt(request.receivedAtGte.getTime());
  if (request.receivedAtLte) list.receivedAtMsLte = asBigInt(request.receivedAtLte.getTime());
  if (startTimeGte != null) list.startTimeNsGte = asBigInt(startTimeGte);
  if (startTimeLte != null) list.startTimeNsLte = asBigInt(startTimeLte);
  if (request.totalTokensGte != null) list.totalTokensGte = asBigInt(request.totalTokensGte);
  if (request.totalTokensLte != null) list.totalTokensLte = asBigInt(request.totalTokensLte);
  if (request.totalCostGte != null) list.totalCostGte = request.totalCostGte;
  if (request.totalCostLte != null) list.totalCostLte = request.totalCostLte;
  return list;
}

function msToNs(ms: number | undefined): number | undefined {
  if (ms == null || !Number.isFinite(ms)) return undefined;
  return ms * 1_000_000;
}

function stringAttr(attrs: Record<string, unknown>, key: string): string | null {
  const value = attrs[key];
  return typeof value === "string" && value.trim() ? value.trim() : null;
}

export function traceRowFromCollector(row: CollectorSpanRow, projectId: string): TraceRow {
  const span = row.span;
  const attrs = structJson(span?.attributes) as Record<string, unknown>;
  const statusCode = span?.statusCode ?? 0;
  const statusMessage = span?.statusMessage ?? "";
  const startTimeNs = span ? Number(span.startTimeNs) : 0;
  return {
    applicationName: span?.name,
    capability: stringAttr(attrs, "overmind.capability.id"),
    capabilityName: stringAttr(attrs, "overmind.capability.name"),
    createdAt: new Date(startTimeNs / 1_000_000).toISOString(),
    durationNs: span ? Number(span.durationNs) : undefined,
    error: statusCode === 2 ? statusMessage || "No error message captured" : null,
    model: row.usage?.model || pickModel(attrs),
    parentSpanId: span?.parentSpanId || null,
    project: projectId,
    serviceName: span?.serviceName,
    source: "overmind",
    spanId: span?.spanId ?? "",
    startTimeNs,
    statusCode,
    statusMessage,
    totalCost: row.usage?.totalCost ?? null,
    totalTokens: asNumber(row.usage?.totalTokens),
    traceId: span?.traceId ?? "",
  };
}

function collectorUsage(usage: CollectorSpanRow["usage"]): TraceUsage | undefined {
  if (!usage) return undefined;
  return {
    cacheReadTokens: asNumber(usage.cacheReadTokens),
    model: usage.model ?? null,
    totalCost: usage.totalCost ?? null,
    totalTokens: asNumber(usage.totalTokens),
  };
}

export function useCollectorTracesList(params: TracesListParams) {
  const { project_id, page = 1, pageSize, search, ordering, filters, enabled = true } = params;
  const request = buildTracesListRequest({
    filters: clean(filters),
    ordering,
    page,
    pageSize,
    projectId: project_id,
    search,
  });

  return useQuery({
    enabled: enabled && !!project_id,
    queryFn: async () => {
      const options = { headers: { "X-Project-Id": project_id } };
      const list = collectorListRequest(request);
      if (request.signalEvent) {
        const events = await signalClient.listSignalEvents(
          { eventId: request.signalEvent, pageSize: 1 },
          options
        );
        const event = events.events[0];
        list.traceIds = event?.details?.traceIds.length
          ? event.details.traceIds
          : event?.traceId
            ? [event.traceId]
            : [];
        if (!list.traceIds.length) return { count: 0, next: null, previous: null, results: [] };
      }
      const raw = await traceClient.listTraces(list, options);
      return {
        count: Number(raw.totalCount),
        next: raw.nextPageToken || null,
        previous: null,
        results: raw.rows.map((row) => traceRowFromCollector(row, project_id)),
      };
    },
    queryKey: ["collector-traces", project_id, page, search, ordering, request, pageSize],
    refetchInterval: 10_000,
  });
}

export function useCollectorTraceDetail(
  traceId: string | undefined,
  projectId: string | undefined
) {
  return useQuery({
    enabled: !!traceId && !!projectId,
    queryFn: async (): Promise<{
      transformedSpans: ReturnType<typeof spanRowFromCollector>[];
      usage?: TraceUsage;
      traceStatus?: TraceStatus;
    }> => {
      const data = await traceClient.getTrace(
        { traceId: traceId! },
        { headers: { "X-Project-Id": projectId! } }
      );
      return {
        transformedSpans: data.spans.map(spanRowFromCollector),
        usage: collectorUsage(data.usage),
      };
    },
    queryKey: ["collector-trace", traceId, projectId],
  });
}

function clean(filters?: Record<string, string | undefined>): Record<string, string> {
  const out: Record<string, string> = {};
  if (!filters) return out;
  for (const [key, value] of Object.entries(filters)) {
    if (value !== undefined && value !== "") out[key] = value;
  }
  return out;
}
