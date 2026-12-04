import type { MetricsAggregation, MetricsRange } from "@/lib/otel-rpc/queries";

const signalDays = [7, 14, 30, 90] as const;
const edgeModes = ["all", "flow", "hierarchy"] as const;
const graphTabs = ["paths", "context"] as const;
const metricTabs = ["overview", "explorer"] as const;
const chartStyles = ["line", "area", "bar"] as const;
const metricAggregations = ["avg", "p50", "p95", "p99", "sum", "min", "max", "count"] as const;
const metricRanges = ["1h", "6h", "24h", "7d", "30d", "all"] as const;

export type SignalDays = (typeof signalDays)[number];
export type GraphEdges = (typeof edgeModes)[number];
export type GraphTab = (typeof graphTabs)[number];
export type MetricsTab = (typeof metricTabs)[number];
export type ChartStyle = (typeof chartStyles)[number];

export type SignalsSearch = {
  projectId?: string;
  service?: string;
  signal?: string;
  unseen?: boolean;
  days?: SignalDays;
  event?: string;
};

export type GraphSearch = {
  projectId?: string;
  service?: string;
  edges?: GraphEdges;
  q?: string;
  node?: string;
  panel?: GraphTab;
  path?: string;
};

export type MetricsSearch = {
  projectId?: string;
  view?: MetricsTab;
  service?: string;
  model?: string;
  range?: MetricsRange;
  q?: string;
  metric?: string;
  agg?: MetricsAggregation;
  group?: string;
  chart?: ChartStyle;
};

export function parseSignalsSearch(search: Record<string, unknown>): SignalsSearch {
  const unseen = flag(search.unseen);
  return {
    days: oneOfNumber(search.days, signalDays),
    event: text(search.event),
    projectId: text(search.projectId),
    service: text(search.service),
    signal: text(search.signal),
    unseen,
  };
}

export function parseGraphSearch(search: Record<string, unknown>): GraphSearch {
  return {
    edges: oneOf(search.edges, edgeModes),
    node: text(search.node),
    panel: oneOf(search.panel, graphTabs),
    path: text(search.path),
    projectId: text(search.projectId),
    q: text(search.q),
    service: text(search.service),
  };
}

export function parseMetricsSearch(search: Record<string, unknown>): MetricsSearch {
  return {
    agg: oneOf(search.agg, metricAggregations),
    chart: oneOf(search.chart, chartStyles),
    group: text(search.group),
    metric: text(search.metric),
    model: text(search.model),
    projectId: text(search.projectId),
    q: text(search.q),
    range: oneOf(search.range, metricRanges),
    service: text(search.service),
    view: oneOf(search.view, metricTabs),
  };
}

function text(value: unknown): string | undefined {
  return typeof value === "string" && value.length > 0 ? value : undefined;
}

function flag(value: unknown): boolean | undefined {
  if (value === true || value === "true") return true;
  if (value === false || value === "false") return false;
  return undefined;
}

function oneOf<T extends string>(value: unknown, allowed: readonly T[]): T | undefined {
  const raw = typeof value === "number" && Number.isFinite(value) ? String(value) : value;
  return typeof raw === "string" && allowed.includes(raw as T) ? (raw as T) : undefined;
}

function oneOfNumber<T extends number>(value: unknown, allowed: readonly T[]): T | undefined {
  const numeric =
    typeof value === "number" ? value : typeof value === "string" ? Number(value) : NaN;
  return allowed.includes(numeric as T) ? (numeric as T) : undefined;
}
