import type { MetricsAggregation, MetricsRange } from "@/lib/queries"
import type { Range } from "@/lib/search"

const signalDays = [7, 14, 30, 90] as const
const logSeverities = ["0", "5", "9", "13", "17", "21"] as const
const edgeModes = ["all", "flow", "hierarchy"] as const
const graphTabs = ["paths", "context"] as const
const metricTabs = ["overview", "explorer"] as const
const chartStyles = ["line", "area", "bar"] as const
const metricAggregations = ["avg", "p50", "p95", "p99", "sum", "min", "max", "count"] as const
const metricRanges = ["1h", "6h", "24h", "7d", "30d", "all"] as const
const logRanges = ["15m", "1h", "24h", "7d", "all"] as const

export type SignalDays = (typeof signalDays)[number]
export type LogSeverity = (typeof logSeverities)[number]
export type GraphEdges = (typeof edgeModes)[number]
export type GraphTab = (typeof graphTabs)[number]
export type MetricsTab = (typeof metricTabs)[number]
export type ChartStyle = (typeof chartStyles)[number]

export type SignalsSearch = {
  service?: string
  signal?: string
  unseen?: boolean
  days?: SignalDays
  event?: string
}

export type GraphSearch = {
  service?: string
  edges?: GraphEdges
  q?: string
  node?: string
  tab?: GraphTab
  path?: string
}

export type LogsSearch = {
  q?: string
  trace?: string
  service?: string
  severity?: LogSeverity
  range?: Range
}

export type MetricsSearch = {
  tab?: MetricsTab
  service?: string
  model?: string
  range?: MetricsRange
  q?: string
  metric?: string
  agg?: MetricsAggregation
  group?: string
  chart?: ChartStyle
}

export function parseSignalsSearch(search: Record<string, unknown>): SignalsSearch {
  const unseen = flag(search.unseen)
  return {
    service: text(search.service),
    signal: text(search.signal),
    unseen,
    days: oneOfNumber(search.days, signalDays),
    event: text(search.event),
  }
}

export function parseGraphSearch(search: Record<string, unknown>): GraphSearch {
  return {
    service: text(search.service),
    edges: oneOf(search.edges, edgeModes),
    q: text(search.q),
    node: text(search.node),
    tab: oneOf(search.tab, graphTabs),
    path: text(search.path),
  }
}

export function parseLogsSearch(search: Record<string, unknown>): LogsSearch {
  return {
    q: text(search.q),
    trace: text(search.trace),
    service: text(search.service),
    severity: oneOf(search.severity, logSeverities),
    range: oneOf(search.range, logRanges),
  }
}

export function parseMetricsSearch(search: Record<string, unknown>): MetricsSearch {
  return {
    tab: oneOf(search.tab, metricTabs),
    service: text(search.service),
    model: text(search.model),
    range: oneOf(search.range, metricRanges),
    q: text(search.q),
    metric: text(search.metric),
    agg: oneOf(search.agg, metricAggregations),
    group: text(search.group),
    chart: oneOf(search.chart, chartStyles),
  }
}

function text(value: unknown): string | undefined {
  return typeof value === "string" && value.length > 0 ? value : undefined
}

function flag(value: unknown): boolean | undefined {
  if (value === true || value === "true") return true
  if (value === false || value === "false") return false
  return undefined
}

function oneOf<T extends string>(value: unknown, allowed: readonly T[]): T | undefined {
  const raw = typeof value === "number" && Number.isFinite(value) ? String(value) : value
  return typeof raw === "string" && allowed.includes(raw as T) ? (raw as T) : undefined
}

function oneOfNumber<T extends number>(value: unknown, allowed: readonly T[]): T | undefined {
  const numeric = typeof value === "number" ? value : typeof value === "string" ? Number(value) : NaN
  return allowed.includes(numeric as T) ? (numeric as T) : undefined
}
