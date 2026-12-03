import { infiniteQueryOptions, queryOptions } from "@tanstack/react-query"

import { graphClient, signalClient, traceClient } from "@/lib/connect"
import { getActiveProjectId } from "@/lib/controlplane"
import { listRequest, type Range, type TracesSearch } from "@/lib/search"

function scopedKey(...parts: unknown[]) {
  return [getActiveProjectId() ?? "", ...parts]
}

const RANGE_MS: Record<Exclude<Range, "all">, number> = {
  "15m": 15 * 60 * 1000,
  "1h": 60 * 60 * 1000,
  "24h": 24 * 60 * 60 * 1000,
  "7d": 7 * 24 * 60 * 60 * 1000,
}

function sinceNs(range: Range): bigint | undefined {
  if (range === "all") return undefined
  return BigInt(Date.now() - RANGE_MS[range]) * 1_000_000n
}

export function tracesQuery(search: TracesSearch) {
  const filters: TracesSearch = {
    q: search.q,
    service: search.service,
    model: search.model,
    status: search.status,
    range: search.range,
    order: search.order,
    asc: search.asc,
    dur: search.dur,
    cost: search.cost,
    tok: search.tok,
    llm: search.llm,
  }
  return infiniteQueryOptions({
    queryKey: scopedKey("traces", filters),
    queryFn: ({ pageParam }) => traceClient.listTraces(listRequest(filters, pageParam)),
    initialPageParam: "",
    getNextPageParam: (page) => page.nextPageToken || undefined,
    structuralSharing: false,
  })
}

export function traceQuery(traceId: string) {
  return queryOptions({
    queryKey: scopedKey("trace", traceId),
    queryFn: () => traceClient.getTrace({ traceId }),
    structuralSharing: false,
  })
}

export function servicesQuery() {
  return queryOptions({
    queryKey: scopedKey("services"),
    queryFn: () => traceClient.listServices({}),
    staleTime: 30_000,
  })
}

export function modelsQuery() {
  return queryOptions({
    queryKey: scopedKey("models"),
    queryFn: () => traceClient.listModels({}),
    staleTime: 30_000,
  })
}

export type MetricsRange = "1h" | "6h" | "24h" | "7d" | "30d" | "all"

const METRICS_RANGE_MS: Record<Exclude<MetricsRange, "all">, number> = {
  "1h": 60 * 60 * 1000,
  "6h": 6 * 60 * 60 * 1000,
  "24h": 24 * 60 * 60 * 1000,
  "7d": 7 * 24 * 60 * 60 * 1000,
  "30d": 30 * 24 * 60 * 60 * 1000,
}

function metricsSinceNs(range: MetricsRange): bigint | undefined {
  if (range === "all") return undefined
  return BigInt(Date.now() - METRICS_RANGE_MS[range]) * 1_000_000n
}

export type TelemetryMetricsFilters = {
  service?: string
  model?: string
  range: MetricsRange
}

export function telemetryMetricsQuery(filters: TelemetryMetricsFilters) {
  return queryOptions({
    queryKey: scopedKey("telemetry-metrics", filters),
    queryFn: () =>
      traceClient.getTelemetryMetrics({
        serviceNames: filters.service ? [filters.service] : [],
        models: filters.model ? [filters.model] : [],
        startTimeNs: metricsSinceNs(filters.range),
      }),
    structuralSharing: false,
  })
}

export type MetricsAggregation = "avg" | "p50" | "p95" | "p99" | "sum" | "min" | "max" | "count"

export type ExploreMetricsFilters = {
  metricName?: string
  service?: string
  range: MetricsRange
  aggregation: MetricsAggregation
  groupBy?: string
}

export function queryMetricsQuery(filters: ExploreMetricsFilters) {
  return queryOptions({
    queryKey: scopedKey("query-metrics", filters),
    queryFn: () =>
      traceClient.queryMetrics({
        metricName: filters.metricName ?? "",
        serviceNames: filters.service ? [filters.service] : [],
        startTimeNs: metricsSinceNs(filters.range),
        aggregation: filters.aggregation,
        groupBy: filters.groupBy ?? "",
      }),
    structuralSharing: false,
  })
}

export type MetricsFilters = {
  q?: string
  service?: string
  type?: string
  traceId?: string
  spanId?: string
  range?: Range
}

export function metricsQuery(filters: MetricsFilters) {
  const range = filters.range ?? "24h"
  return infiniteQueryOptions({
    queryKey: scopedKey("metrics", filters),
    queryFn: ({ pageParam }) =>
      traceClient.listMetrics({
        pageSize: 50,
        pageToken: pageParam,
        nameContains: filters.q ?? "",
        serviceNames: filters.service ? [filters.service] : [],
        metricType: filters.type ?? "",
        traceId: filters.traceId ?? "",
        spanId: filters.spanId ?? "",
        startTimeNsGte: sinceNs(range),
      }),
    initialPageParam: "",
    getNextPageParam: (page) => page.nextPageToken || undefined,
    structuralSharing: false,
  })
}

export type LogsFilters = {
  q?: string
  service?: string
  traceId?: string
  spanId?: string
  severityMin?: number
  range?: Range
}

export function logsQuery(filters: LogsFilters) {
  const range = filters.range ?? "24h"
  return infiniteQueryOptions({
    queryKey: scopedKey("logs", filters),
    queryFn: ({ pageParam }) =>
      traceClient.listLogs({
        pageSize: 50,
        pageToken: pageParam,
        bodyContains: filters.q ?? "",
        serviceNames: filters.service ? [filters.service] : [],
        traceId: filters.traceId ?? "",
        spanId: filters.spanId ?? "",
        severityMin: filters.severityMin,
        startTimeNsGte: sinceNs(range),
      }),
    initialPageParam: "",
    getNextPageParam: (page) => page.nextPageToken || undefined,
    structuralSharing: false,
  })
}

export function traceEventsQuery(traceId: string) {
  return queryOptions({
    queryKey: scopedKey("trace", traceId, "events"),
    queryFn: () => traceClient.listEvents({ traceId, pageSize: 200 }),
    structuralSharing: false,
  })
}

export function traceLogsQuery(traceId: string) {
  return queryOptions({
    queryKey: scopedKey("trace", traceId, "logs"),
    queryFn: () => traceClient.listLogs({ traceId, pageSize: 200 }),
    structuralSharing: false,
  })
}

export function traceMetricsQuery(traceId: string) {
  return queryOptions({
    queryKey: scopedKey("trace", traceId, "metrics"),
    queryFn: () => traceClient.listMetrics({ traceId, pageSize: 200 }),
    structuralSharing: false,
  })
}

export type SignalEventsFilters = {
  serviceName?: string
  signalType?: string
  severity?: string
  unseenOnly?: boolean
  traceId?: string
  sinceMs?: bigint
}

export function signalEventsQuery(filters: SignalEventsFilters) {
  return infiniteQueryOptions({
    queryKey: scopedKey("signals", "events", filters),
    queryFn: ({ pageParam }) =>
      signalClient.listSignalEvents({
        pageSize: 50,
        pageToken: pageParam,
        serviceName: filters.serviceName ?? "",
        signalType: filters.signalType ?? "",
        severity: filters.severity ?? "",
        unseenOnly: filters.unseenOnly ?? false,
        traceId: filters.traceId ?? "",
        sinceMs: filters.sinceMs,
      }),
    initialPageParam: "",
    getNextPageParam: (page) => page.nextPageToken || undefined,
    structuralSharing: false,
  })
}

export function signalInsightsQuery(days: number, serviceName?: string) {
  return queryOptions({
    queryKey: scopedKey("signals", "insights", days, serviceName ?? ""),
    queryFn: () =>
      signalClient.getSignalInsights({
        days,
        serviceName: serviceName ?? "",
      }),
    structuralSharing: false,
  })
}

export function signalCatalogQuery(serviceName?: string) {
  return queryOptions({
    queryKey: scopedKey("signals", "catalog", serviceName ?? ""),
    queryFn: () =>
      signalClient.listSignalCatalog({
        serviceName: serviceName ?? "",
      }),
    structuralSharing: false,
  })
}

export function graphQuery(serviceName?: string, limitPaths = 200) {
  return queryOptions({
    queryKey: scopedKey("graph", "overview", serviceName ?? "", limitPaths),
    queryFn: () =>
      graphClient.getGraph({
        serviceName: serviceName ?? "",
        limitPaths,
      }),
    structuralSharing: false,
  })
}

export function listPathsQuery(serviceName?: string, nodeId?: string, limit = 200) {
  return queryOptions({
    queryKey: scopedKey("graph", "paths", serviceName ?? "", nodeId ?? "", limit),
    queryFn: () =>
      graphClient.listPaths({
        serviceName: serviceName ?? "",
        nodeId: nodeId ?? "",
        limit,
      }),
    structuralSharing: false,
  })
}

export function pathDetailQuery(pathId: string, traceLimit = 100) {
  return queryOptions({
    queryKey: scopedKey("graph", "path-detail", pathId, traceLimit),
    queryFn: () =>
      graphClient.getPathDetail({
        pathId,
        traceLimit,
      }),
    enabled: pathId.length > 0,
    structuralSharing: false,
  })
}
