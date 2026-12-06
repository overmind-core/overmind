import { infiniteQueryOptions, queryOptions } from "@tanstack/react-query";

import { graphClient, signalClient, traceClient } from "@/lib/otel-rpc/connect";
import type { ListSignalEventsResponse, SignalEvent } from "@/lib/otel-rpc/gen/v1/signals_pb";
import type {
  ListMetricsResponse,
  ListTracesResponse,
  SpanEvent,
} from "@/lib/otel-rpc/gen/v1/trace_pb";
import { getActiveProjectId } from "@/lib/otel-rpc/project";
import { listRequest, type Range, type TracesSearch } from "@/lib/otel-rpc/search";

function scopedKey(...parts: unknown[]) {
  return [getActiveProjectId() ?? "", ...parts];
}

const RANGE_MS: Record<Exclude<Range, "all">, number> = {
  "1h": 60 * 60 * 1000,
  "7d": 7 * 24 * 60 * 60 * 1000,
  "15m": 15 * 60 * 1000,
  "24h": 24 * 60 * 60 * 1000,
};

function sinceNs(range: Range): bigint | undefined {
  if (range === "all") return undefined;
  return BigInt(Date.now() - RANGE_MS[range]) * 1_000_000n;
}

export function tracesQuery(search: TracesSearch) {
  const filters: TracesSearch = {
    asc: search.asc,
    cost: search.cost,
    dur: search.dur,
    llm: search.llm,
    model: search.model,
    order: search.order,
    q: search.q,
    range: search.range,
    service: search.service,
    status: search.status,
    tok: search.tok,
  };
  return infiniteQueryOptions<ListTracesResponse>({
    getNextPageParam: (page) => page.nextPageToken || undefined,
    initialPageParam: "",
    queryFn: ({ pageParam }) => traceClient.listTraces(listRequest(filters, pageParam as string)),
    queryKey: scopedKey("traces", filters),
    structuralSharing: false,
  });
}

export function traceQuery(traceId: string) {
  return queryOptions({
    queryFn: () => traceClient.getTrace({ traceId }),
    queryKey: scopedKey("trace", traceId),
    structuralSharing: false,
  });
}

export function servicesQuery() {
  return queryOptions({
    queryFn: () => traceClient.listServices({}),
    queryKey: scopedKey("services"),
    staleTime: 30_000,
  });
}

export function modelsQuery() {
  return queryOptions({
    queryFn: () => traceClient.listModels({}),
    queryKey: scopedKey("models"),
    staleTime: 30_000,
  });
}

export type MetricsRange = "1h" | "6h" | "24h" | "7d" | "30d" | "all";

const METRICS_RANGE_MS: Record<Exclude<MetricsRange, "all">, number> = {
  "1h": 60 * 60 * 1000,
  "6h": 6 * 60 * 60 * 1000,
  "7d": 7 * 24 * 60 * 60 * 1000,
  "24h": 24 * 60 * 60 * 1000,
  "30d": 30 * 24 * 60 * 60 * 1000,
};

function metricsSinceNs(range: MetricsRange): bigint | undefined {
  if (range === "all") return undefined;
  return BigInt(Date.now() - METRICS_RANGE_MS[range]) * 1_000_000n;
}

export type TelemetryMetricsFilters = {
  startTimeNs?: bigint;
  endTimeNs?: bigint;
  service?: string;
  model?: string;
  range: MetricsRange;
};

const SCORE_PAGE_SIZE = 500;
const SCORE_PAGE_CAP = 8;

export function scoreEventsQuery(filters: TelemetryMetricsFilters) {
  return queryOptions({
    queryFn: async () => {
      const events: SpanEvent[] = [];
      let pageToken = "";
      let truncated = false;
      for (let page = 0; page < SCORE_PAGE_CAP; page++) {
        const response = await traceClient.listEvents({
          nameContains: "overmind.score",
          pageSize: SCORE_PAGE_SIZE,
          pageToken,
          serviceNames: filters.service ? [filters.service] : [],
          startTimeNsGte: metricsSinceNs(filters.range),
        });
        events.push(...response.events);
        if (!response.nextPageToken) {
          truncated = false;
          break;
        }
        pageToken = response.nextPageToken;
        truncated = true;
      }
      return { events, truncated };
    },
    queryKey: scopedKey("score-events", filters),
    structuralSharing: false,
  });
}

export function telemetryMetricsQuery(filters: TelemetryMetricsFilters) {
  return queryOptions({
    queryFn: () =>
      traceClient.getTelemetryMetrics({
        endTimeNs: filters.endTimeNs,
        models: filters.model ? [filters.model] : [],
        serviceNames: filters.service ? [filters.service] : [],
        startTimeNs: filters.startTimeNs ?? metricsSinceNs(filters.range),
      }),
    queryKey: scopedKey("telemetry-metrics", {
      ...filters,
      endTimeNs: filters.endTimeNs?.toString(),
      startTimeNs: filters.startTimeNs?.toString(),
    }),
    structuralSharing: false,
  });
}

export type MetricsAggregation = "avg" | "p50" | "p95" | "p99" | "sum" | "min" | "max" | "count";

export type ExploreMetricsFilters = {
  metricName?: string;
  service?: string;
  range: MetricsRange;
  aggregation: MetricsAggregation;
  groupBy?: string;
};

export function queryMetricsQuery(filters: ExploreMetricsFilters) {
  return queryOptions({
    queryFn: () =>
      traceClient.queryMetrics({
        aggregation: filters.aggregation,
        groupBy: filters.groupBy ?? "",
        metricName: filters.metricName ?? "",
        serviceNames: filters.service ? [filters.service] : [],
        startTimeNs: metricsSinceNs(filters.range),
      }),
    queryKey: scopedKey("query-metrics", filters),
    structuralSharing: false,
  });
}

export type MetricsFilters = {
  q?: string;
  service?: string;
  type?: string;
  traceId?: string;
  spanId?: string;
  range?: Range;
};

export function metricsQuery(filters: MetricsFilters) {
  const range = filters.range ?? "24h";
  return infiniteQueryOptions<ListMetricsResponse>({
    getNextPageParam: (page) => page.nextPageToken || undefined,
    initialPageParam: "",
    queryFn: ({ pageParam }) =>
      traceClient.listMetrics({
        metricType: filters.type ?? "",
        nameContains: filters.q ?? "",
        pageSize: 50,
        pageToken: pageParam as string,
        serviceNames: filters.service ? [filters.service] : [],
        spanId: filters.spanId ?? "",
        startTimeNsGte: sinceNs(range),
        traceId: filters.traceId ?? "",
      }),
    queryKey: scopedKey("metrics", filters),
    structuralSharing: false,
  });
}

export function traceEventsQuery(traceId: string) {
  return queryOptions({
    queryFn: () => traceClient.listEvents({ pageSize: 200, traceId }),
    queryKey: scopedKey("trace", traceId, "events"),
    structuralSharing: false,
  });
}

export function traceLogsQuery(traceId: string) {
  return queryOptions({
    queryFn: () => traceClient.listLogs({ pageSize: 200, traceId }),
    queryKey: scopedKey("trace", traceId, "logs"),
    structuralSharing: false,
  });
}

export function traceMetricsQuery(traceId: string) {
  return queryOptions({
    queryFn: () => traceClient.listMetrics({ pageSize: 200, traceId }),
    queryKey: scopedKey("trace", traceId, "metrics"),
    structuralSharing: false,
  });
}

export type SignalEventsFilters = {
  serviceName?: string;
  signalType?: string;
  severity?: string;
  unseenOnly?: boolean;
  traceId?: string;
  sinceMs?: bigint;
  untilMs?: bigint;
};

export function signalEventsQuery(filters: SignalEventsFilters) {
  return infiniteQueryOptions<ListSignalEventsResponse>({
    getNextPageParam: (page) => page.nextPageToken || undefined,
    initialPageParam: "",
    queryFn: async ({ pageParam, signal }) => {
      let pageToken = pageParam as string;
      while (true) {
        const page = await signalClient.listSignalEvents(
          {
            pageSize: 50,
            pageToken,
            serviceName: filters.serviceName ?? "",
            severity: filters.severity ?? "",
            signalType: filters.signalType ?? "",
            sinceMs: filters.sinceMs,
            traceId: filters.traceId ?? "",
            unseenOnly: filters.unseenOnly ?? false,
          },
          { signal }
        );
        if (filters.untilMs === undefined) return page;
        const events = page.events.filter((event) => event.occurredAtMs < filters.untilMs!);
        if (events.length || !page.nextPageToken) return { ...page, events };
        pageToken = page.nextPageToken;
      }
    },
    queryKey: scopedKey("signals", "events", {
      ...filters,
      sinceMs: filters.sinceMs?.toString(),
      untilMs: filters.untilMs?.toString(),
    }),
    structuralSharing: false,
  });
}

export function signalInsightsQuery(days: number, serviceName?: string) {
  return queryOptions({
    queryFn: () =>
      signalClient.getSignalInsights({
        days,
        serviceName: serviceName ?? "",
      }),
    queryKey: scopedKey("signals", "insights", days, serviceName ?? ""),
    structuralSharing: false,
  });
}

export function signalDayEventsQuery(day: string, serviceName?: string, signalType?: string) {
  return queryOptions({
    queryFn: async (): Promise<SignalEvent[]> => {
      const startMs = Date.parse(`${day}T00:00:00Z`);
      const endMs = startMs + 86_400_000;
      const events: SignalEvent[] = [];
      let pageToken = "";
      do {
        const page = await signalClient.listSignalEvents({
          pageSize: 200,
          pageToken,
          serviceName: serviceName ?? "",
          signalType: signalType ?? "",
          sinceMs: BigInt(startMs),
        });
        events.push(...page.events.filter((event) => Number(event.occurredAtMs) < endMs));
        pageToken = page.nextPageToken;
      } while (pageToken);
      return events;
    },
    queryKey: scopedKey("signals", "day", day, serviceName ?? "", signalType ?? ""),
    structuralSharing: false,
  });
}

export function signalCatalogQuery(serviceName?: string) {
  return queryOptions({
    queryFn: () =>
      signalClient.listSignalCatalog({
        serviceName: serviceName ?? "",
      }),
    queryKey: scopedKey("signals", "catalog", serviceName ?? ""),
    structuralSharing: false,
  });
}

export function graphQuery(serviceName?: string, limitPaths = 200) {
  return queryOptions({
    queryFn: () =>
      graphClient.getGraph({
        limitPaths,
        serviceName: serviceName ?? "",
      }),
    queryKey: scopedKey("graph", "overview", serviceName ?? "", limitPaths),
    structuralSharing: false,
  });
}

export function listPathsQuery(serviceName?: string, nodeId?: string, limit = 200) {
  return queryOptions({
    queryFn: () =>
      graphClient.listPaths({
        limit,
        nodeId: nodeId ?? "",
        serviceName: serviceName ?? "",
      }),
    queryKey: scopedKey("graph", "paths", serviceName ?? "", nodeId ?? "", limit),
    structuralSharing: false,
  });
}

export function pathDetailQuery(pathId: string, traceLimit = 100) {
  return queryOptions({
    enabled: pathId.length > 0,
    queryFn: () =>
      graphClient.getPathDetail({
        pathId,
        traceLimit,
      }),
    queryKey: scopedKey("graph", "path-detail", pathId, traceLimit),
    structuralSharing: false,
  });
}
