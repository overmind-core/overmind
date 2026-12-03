import { useEffect, useMemo, useState } from "react"
import { useInfiniteQuery, useQuery } from "@tanstack/react-query"
import { Link, useParams } from "@tanstack/react-router"
import { ChevronDown, ChevronRight, ExternalLink, RefreshCw, Search } from "lucide-react"
import {
  Area,
  AreaChart,
  Bar,
  BarChart,
  CartesianGrid,
  Line,
  LineChart,
  ReferenceDot,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts"

import { AttributeSections } from "@/components/span-attributes"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import { Skeleton } from "@/components/ui/skeleton"
import type { MetricCatalogEntry, MetricPoint } from "@/gen/v1/trace_pb"
import { errorMessage } from "@/lib/error"
import { formatMetricValue, formatTime } from "@/lib/format"
import type { MetricsSearch } from "@/lib/page-search"
import {
  metricsQuery,
  queryMetricsQuery,
  servicesQuery,
  type MetricsAggregation,
} from "@/lib/queries"
import {
  CHART_COLORS,
  METRICS_RANGES,
  formatBucketFull,
  formatBucketStep,
  formatBucketTick,
  formatCompact,
  formatMetricNumber,
  nsToMs,
} from "./format"

type ChartStyle = "line" | "area" | "bar"

const AGGREGATIONS: { value: MetricsAggregation; label: string }[] = [
  { value: "avg", label: "avg" },
  { value: "p50", label: "p50" },
  { value: "p95", label: "p95" },
  { value: "p99", label: "p99" },
  { value: "sum", label: "sum" },
  { value: "min", label: "min" },
  { value: "max", label: "max" },
  { value: "count", label: "count" },
]

const CHART_STYLES: { value: ChartStyle; label: string }[] = [
  { value: "line", label: "Line" },
  { value: "area", label: "Area" },
  { value: "bar", label: "Bar" },
]

const AXIS_TICK = { fill: "#a9a39c", fontSize: 11 }
const GRID_STROKE = "#2a2724"
const EMPTY_CATALOG: MetricCatalogEntry[] = []
const EMPTY_KEYS: string[] = []

export function ExplorerTab({
  search,
  update,
}: {
  search: MetricsSearch
  update: (patch: Partial<MetricsSearch>) => void
}) {
  const { projectId } = useParams({ from: "/$projectId" })
  const service = search.service ?? ""
  const range = search.range ?? "all"
  const aggregation = search.agg ?? "avg"
  const groupBy = search.group ?? ""
  const chartStyle = search.chart ?? "line"
  const selectedName = search.metric ?? ""
  const [catalogQuery, setCatalogQuery] = useState(search.q ?? "")
  const [hiddenSeries, setHiddenSeries] = useState<Set<string>>(() => new Set())
  const [rawOpen, setRawOpen] = useState(false)

  useEffect(() => {
    setCatalogQuery(search.q ?? "")
  }, [search.q])

  useEffect(() => {
    const handle = window.setTimeout(() => {
      const next = catalogQuery.trim()
      if (next === (search.q ?? "")) return
      update({ q: next || undefined })
    }, 250)
    return () => window.clearTimeout(handle)
  }, [catalogQuery, search.q, update])

  const services = useQuery(servicesQuery())
  const explored = useQuery(
    queryMetricsQuery({
      metricName: selectedName || undefined,
      service: service || undefined,
      range,
      aggregation,
      groupBy: groupBy || undefined,
    }),
  )

  const data = explored.data
  const catalog = data?.catalog ?? EMPTY_CATALOG
  const selectedMetric = data?.selectedMetric
  const activeMetricName = selectedMetric?.name ?? selectedName

  const filteredCatalog = useMemo(() => {
    const needle = catalogQuery.trim().toLowerCase()
    if (!needle) return catalog
    return catalog.filter(
      (entry) =>
        entry.name.toLowerCase().includes(needle) ||
        entry.description.toLowerCase().includes(needle) ||
        entry.unit.toLowerCase().includes(needle) ||
        entry.kind.toLowerCase().includes(needle),
    )
  }, [catalog, catalogQuery])

  const { mergedRows, seriesKeys, spanMs, latestBySeries } = useMemo(() => {
    const byTs = new Map<number, Record<string, number>>()
    const keys: string[] = []
    const latest = new Map<string, number>()

    for (const s of data?.series ?? []) {
      keys.push(s.label)
      for (const pt of s.points) {
        const ts = nsToMs(pt.bucketStartNs)
        let row = byTs.get(ts)
        if (!row) {
          row = { ts }
          byTs.set(ts, row)
        }
        row[s.label] = pt.value
        latest.set(s.label, pt.value)
      }
    }
    const rows = Array.from(byTs.values()).sort((a, b) => (a.ts ?? 0) - (b.ts ?? 0))
    const span = rows.length >= 2 ? (rows[rows.length - 1]?.ts ?? 0) - (rows[0]?.ts ?? 0) : 0
    return { mergedRows: rows, seriesKeys: keys, spanMs: span, latestBySeries: latest }
  }, [data])

  const exemplarDots = useMemo(() => {
    if (!data?.exemplars.length || mergedRows.length === 0) return []
    const bucketMs = Math.max(1, Number(data.bucketSeconds) * 1000)
    const validTs = new Set(mergedRows.map((r) => r.ts))
    const dots: { ts: number; value: number; traceId: string }[] = []
    for (const ex of data.exemplars) {
      const rawTs = nsToMs(ex.timeNs)
      const snapped = Math.floor(rawTs / bucketMs) * bucketMs
      if (validTs.has(snapped)) {
        dots.push({ ts: snapped, value: ex.value, traceId: ex.traceId })
      }
    }
    return dots.slice(0, 20)
  }, [data, mergedRows])

  const histogramData = useMemo(() => {
    const buckets = data?.histogramBuckets ?? []
    const total = buckets.reduce((acc, b) => acc + Number(b.count), 0)
    return buckets.map((b) => ({
      label: b.label,
      count: Number(b.count),
      share: total > 0 ? Number(b.count) / total : 0,
    }))
  }, [data])

  const unit = selectedMetric?.unit ?? ""
  const effectiveUnit = aggregation === "count" ? "" : unit

  function handleSelectMetric(entry: MetricCatalogEntry) {
    update({ metric: entry.name, group: undefined })
    setHiddenSeries(new Set())
    setRawOpen(false)
  }

  function toggleSeries(label: string) {
    setHiddenSeries((prev) => {
      const next = new Set(prev)
      if (next.has(label)) next.delete(label)
      else next.add(label)
      return next
    })
  }

  const attributeKeys = selectedMetric?.attributeKeys ?? EMPTY_KEYS
  const groupByOptions = useMemo(() => {
    const opts: { value: string; label: string }[] = [
      { value: "__none__", label: "None (overall)" },
      { value: "service_name", label: "service.name" },
    ]
    for (const key of attributeKeys) {
      if (key !== "service.name" && key !== "service_name") {
        opts.push({ value: key, label: key })
      }
    }
    return opts
  }, [attributeKeys])

  return (
    <div className="grid min-h-0 flex-1 grid-cols-1 md:grid-cols-[18rem_minmax(0,1fr)] lg:grid-cols-[19rem_minmax(0,1fr)]">
      {/* Left Catalog Sidebar */}
      <aside className="flex max-h-[36vh] min-h-0 flex-col border-b border-border/70 bg-card md:max-h-none md:border-r md:border-b-0">
        <div className="grid gap-2 border-b border-border/70 p-3">
          <div className="relative">
            <Search className="pointer-events-none absolute top-1/2 left-2.5 size-3.5 -translate-y-1/2 text-muted-foreground" />
            <Input
              value={catalogQuery}
              onChange={(e) => setCatalogQuery(e.target.value)}
              placeholder="Search OTLP metrics…"
              className="h-8 pl-8 text-xs"
            />
          </div>
          <Select
            value={service || "__all__"}
            onValueChange={(value) => {
              update({ service: value === "__all__" ? undefined : value })
              setHiddenSeries(new Set())
            }}
          >
            <SelectTrigger className="h-8 w-full text-xs">
              <SelectValue placeholder="All services" />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value="__all__">All services</SelectItem>
              {(services.data?.serviceNames ?? []).map((name) => (
                <SelectItem key={name} value={name}>
                  {name}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        </div>

        <div className="flex items-center justify-between border-b border-border/60 px-3 py-1.5 text-[11px] text-muted-foreground">
          <span>Metric catalog</span>
          <span>{filteredCatalog.length} metrics</span>
        </div>

        {explored.isPending ? (
          <div className="grid gap-2 p-3">
            {Array.from({ length: 6 }, (_, i) => (
              <Skeleton key={i} className="h-14 w-full" />
            ))}
          </div>
        ) : filteredCatalog.length === 0 ? (
          <div className="p-5 text-center text-xs text-muted-foreground">
            {catalog.length === 0
              ? "No OTLP metric points ingested yet. Export metrics to /api/v1/metrics to explore them here."
              : "No metrics match your search."}
          </div>
        ) : (
          <ul className="min-h-0 flex-1 overflow-y-auto divide-y divide-border/60">
            {filteredCatalog.map((entry) => {
              const active = entry.name === activeMetricName
              return (
                <li key={entry.name}>
                  <button
                    type="button"
                    onClick={() => handleSelectMetric(entry)}
                    aria-current={active ? "true" : undefined}
                    className={`flex w-full flex-col gap-1.5 border-l-2 px-3 py-2.5 text-left transition-colors ${
                      active
                        ? "border-l-info bg-wash-raised"
                        : "border-l-transparent hover:bg-wash-subtle"
                    }`}
                  >
                    <div className="flex items-center justify-between gap-2">
                      <span className="truncate font-mono text-xs font-medium text-foreground" title={entry.name}>
                        {entry.name}
                      </span>
                      <KindBadge kind={entry.kind} />
                    </div>
                    <div className="flex items-center justify-between gap-2">
                      <div className="flex min-w-0 items-baseline gap-1.5">
                        <span className="font-mono text-xs font-semibold text-foreground">
                          {formatMetricNumber(entry.latestValue, entry.unit)}
                        </span>
                        <span className="truncate text-[11px] text-muted-foreground">
                          {formatCompact(entry.pointCount)} pts
                        </span>
                      </div>
                      <Sparkline values={entry.sparkline} active={active} />
                    </div>
                  </button>
                </li>
              )
            })}
          </ul>
        )}
      </aside>

      {/* Right Explorer Canvas */}
      <div className="flex min-h-0 min-w-0 flex-col overflow-y-auto bg-background">
        {explored.isPending ? (
          <div className="grid gap-4 p-5">
            <Skeleton className="h-16 w-full" />
            <Skeleton className="h-72 w-full" />
          </div>
        ) : explored.isError ? (
          <p className="p-6 text-sm text-destructive">{errorMessage(explored.error)}</p>
        ) : !selectedMetric ? (
          <div className="flex flex-1 flex-col items-center justify-center gap-2 p-10 text-center">
            <p className="text-sm font-medium text-foreground">No OTLP metrics available in this range</p>
            <p className="max-w-md text-xs text-muted-foreground">
              Send OpenTelemetry metrics (Gauge, Sum, or Histogram) to <code className="text-foreground">/api/v1/metrics</code> or switch to the Overview tab for span-derived RED &amp; GenAI metrics.
            </p>
          </div>
        ) : (
          <div className="grid gap-4 p-4">
            {/* Metric Header */}
            <div className="flex flex-wrap items-start justify-between gap-3 rounded-md border border-border bg-card p-4">
              <div className="grid gap-1.5">
                <div className="flex flex-wrap items-center gap-2">
                  <h2 className="font-mono text-base font-semibold text-foreground">{selectedMetric.name}</h2>
                  <KindBadge kind={selectedMetric.kind} />
                  {selectedMetric.unit ? (
                    <span className="rounded-xs border border-border bg-background px-1.5 py-0.5 font-mono text-[11px] text-muted-foreground">
                      unit: {selectedMetric.unit}
                    </span>
                  ) : null}
                  {data && data.bucketSeconds > 0n ? (
                    <span className="text-xs text-muted-foreground">
                      · {formatBucketStep(data.bucketSeconds)} buckets
                    </span>
                  ) : null}
                </div>
                {selectedMetric.description ? (
                  <p className="text-xs text-muted-foreground">{selectedMetric.description}</p>
                ) : null}
                {selectedMetric.services.length > 0 ? (
                  <div className="flex flex-wrap items-center gap-1.5 pt-0.5">
                    <span className="text-[11px] text-muted-foreground">Services:</span>
                    {selectedMetric.services.map((svc) => (
                      <span
                        key={svc}
                        className="rounded-xs border border-border/70 bg-background px-1.5 py-0.5 font-mono text-[11px] text-foreground"
                      >
                        {svc}
                      </span>
                    ))}
                  </div>
                ) : null}
              </div>

              <Button
                type="button"
                variant="secondary"
                size="sm"
                onClick={() => void explored.refetch()}
                disabled={explored.isFetching}
                className="h-8 gap-1.5 text-xs"
              >
                <RefreshCw className={`size-3.5 ${explored.isFetching ? "animate-spin" : ""}`} />
                Refresh
              </Button>
            </div>

            {/* Query Toolbar */}
            <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-border bg-card px-3 py-2.5">
              <div className="flex flex-wrap items-center gap-2">
                <label className="flex items-center gap-1.5 text-xs text-muted-foreground">
                  <span>Agg</span>
                  <Select
                    value={aggregation}
                    onValueChange={(value) =>
                      update({ agg: value === "avg" ? undefined : (value as MetricsAggregation) })
                    }
                  >
                    <SelectTrigger className="h-8 w-24 font-mono text-xs text-foreground">
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      {AGGREGATIONS.map((agg) => (
                        <SelectItem key={agg.value} value={agg.value} className="font-mono text-xs">
                          {agg.label}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                </label>

                <label className="flex items-center gap-1.5 text-xs text-muted-foreground">
                  <span>Group by</span>
                  <Select
                    value={groupBy || "__none__"}
                    onValueChange={(value) => {
                      update({ group: value === "__none__" ? undefined : value })
                      setHiddenSeries(new Set())
                    }}
                  >
                    <SelectTrigger className="h-8 w-44 font-mono text-xs text-foreground">
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      {groupByOptions.map((opt) => (
                        <SelectItem key={opt.value} value={opt.value} className="font-mono text-xs">
                          {opt.label}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                </label>

                <div className="inline-flex items-center rounded-sm border border-border bg-background p-0.5">
                  {CHART_STYLES.map((style) => {
                    const active = chartStyle === style.value
                    return (
                      <button
                        key={style.value}
                        type="button"
                        onClick={() => update({ chart: style.value === "line" ? undefined : style.value })}
                        className={`rounded-xs px-2 py-1 text-xs font-medium transition-colors ${
                          active
                            ? "bg-foreground text-background"
                            : "text-muted-foreground hover:bg-wash-subtle hover:text-foreground"
                        }`}
                      >
                        {style.label}
                      </button>
                    )
                  })}
                </div>
              </div>

              <div className="inline-flex items-center rounded-sm border border-border bg-background p-0.5">
                {METRICS_RANGES.map((item) => {
                  const active = range === item.value
                  return (
                    <button
                      key={item.value}
                      type="button"
                      onClick={() => update({ range: item.value === "all" ? undefined : item.value })}
                      className={`rounded-xs px-2 py-1 text-xs font-medium transition-colors ${
                        active
                          ? "bg-foreground text-background"
                          : "text-muted-foreground hover:bg-wash-subtle hover:text-foreground"
                      }`}
                    >
                      {item.label}
                    </button>
                  )
                })}
              </div>
            </div>

            {/* Summary Stat Strip */}
            {data?.summary ? (
              <div className="grid grid-cols-2 gap-2 sm:grid-cols-4 lg:grid-cols-7">
                <MiniStat label="Latest" value={formatMetricNumber(data.summary.latest, unit)} emphasize />
                <MiniStat label="Avg" value={formatMetricNumber(data.summary.avg, unit)} />
                <MiniStat label="P50" value={formatMetricNumber(data.summary.p50, unit)} />
                <MiniStat label="P95" value={formatMetricNumber(data.summary.p95, unit)} />
                <MiniStat label="P99" value={formatMetricNumber(data.summary.p99, unit)} />
                <MiniStat
                  label="Min / Max"
                  value={`${formatMetricNumber(data.summary.min, "")} / ${formatMetricNumber(data.summary.max, unit)}`}
                />
                <MiniStat label="Points" value={Number(data.summary.totalPoints).toLocaleString()} />
              </div>
            ) : null}

            {/* Primary Time-Series Chart */}
            <div className="rounded-md border border-border bg-card p-4">
              <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
                <div>
                  <h3 className="text-sm font-semibold text-foreground">
                    Time Series ({aggregation}
                    {groupBy ? ` by ${groupBy}` : ""})
                  </h3>
                  <p className="text-xs text-muted-foreground">
                    Click legend items to toggle series visibility
                    {exemplarDots.length > 0 ? " · Gold markers indicate trace exemplars" : ""}
                  </p>
                </div>
              </div>

              {mergedRows.length === 0 ? (
                <div className="flex h-64 items-center justify-center rounded-sm border border-dashed border-border/60 text-xs text-muted-foreground">
                  No bucketed samples available for this query.
                </div>
              ) : (
                <>
                  <ResponsiveContainer width="100%" height={280}>
                    {chartStyle === "bar" ? (
                      <BarChart data={mergedRows} margin={{ top: 8, right: 16, left: 0, bottom: 0 }}>
                        <CartesianGrid stroke={GRID_STROKE} strokeDasharray="3 3" vertical={false} />
                        <XAxis
                          dataKey="ts"
                          tickFormatter={(v: number) => formatBucketTick(v, spanMs)}
                          tick={AXIS_TICK}
                          stroke="#3a3633"
                          tickLine={false}
                          minTickGap={32}
                        />
                        <YAxis
                          tickFormatter={(v: number) => formatMetricNumber(v, effectiveUnit)}
                          tick={AXIS_TICK}
                          stroke="#3a3633"
                          tickLine={false}
                          axisLine={false}
                          width={64}
                        />
                        <Tooltip
                          content={({ active, payload, label }) => (
                            <ExplorerTooltip
                              active={active}
                              label={formatBucketFull(Number(label))}
                              unit={effectiveUnit}
                              payload={payload}
                            />
                          )}
                        />
                        {seriesKeys.map((key, idx) =>
                          hiddenSeries.has(key) ? null : (
                            <Bar
                              key={key}
                              dataKey={key}
                              name={key}
                              fill={CHART_COLORS[idx % CHART_COLORS.length]}
                              fillOpacity={0.85}
                              radius={[2, 2, 0, 0]}
                              maxBarSize={28}
                            />
                          ),
                        )}
                      </BarChart>
                    ) : chartStyle === "area" ? (
                      <AreaChart data={mergedRows} margin={{ top: 8, right: 16, left: 0, bottom: 0 }}>
                        <CartesianGrid stroke={GRID_STROKE} strokeDasharray="3 3" vertical={false} />
                        <XAxis
                          dataKey="ts"
                          tickFormatter={(v: number) => formatBucketTick(v, spanMs)}
                          tick={AXIS_TICK}
                          stroke="#3a3633"
                          tickLine={false}
                          minTickGap={32}
                        />
                        <YAxis
                          tickFormatter={(v: number) => formatMetricNumber(v, effectiveUnit)}
                          tick={AXIS_TICK}
                          stroke="#3a3633"
                          tickLine={false}
                          axisLine={false}
                          width={64}
                        />
                        <Tooltip
                          content={({ active, payload, label }) => (
                            <ExplorerTooltip
                              active={active}
                              label={formatBucketFull(Number(label))}
                              unit={effectiveUnit}
                              payload={payload}
                            />
                          )}
                        />
                        {seriesKeys.map((key, idx) => {
                          if (hiddenSeries.has(key)) return null
                          const color = CHART_COLORS[idx % CHART_COLORS.length]
                          return (
                            <Area
                              key={key}
                              type="monotone"
                              dataKey={key}
                              name={key}
                              stroke={color}
                              fill={color}
                              fillOpacity={0.18}
                              strokeWidth={1.75}
                              dot={mergedRows.length <= 24 ? { r: 2.5 } : false}
                              activeDot={{ r: 4 }}
                              connectNulls
                            />
                          )
                        })}
                        {exemplarDots.map((dot, idx) => (
                          <ReferenceDot
                            key={`${dot.traceId}-${idx}`}
                            x={dot.ts}
                            y={dot.value}
                            r={4}
                            fill="#e6a647"
                            stroke="#0e0c09"
                            strokeWidth={1.5}
                          />
                        ))}
                      </AreaChart>
                    ) : (
                      <LineChart data={mergedRows} margin={{ top: 8, right: 16, left: 0, bottom: 0 }}>
                        <CartesianGrid stroke={GRID_STROKE} strokeDasharray="3 3" vertical={false} />
                        <XAxis
                          dataKey="ts"
                          tickFormatter={(v: number) => formatBucketTick(v, spanMs)}
                          tick={AXIS_TICK}
                          stroke="#3a3633"
                          tickLine={false}
                          minTickGap={32}
                        />
                        <YAxis
                          tickFormatter={(v: number) => formatMetricNumber(v, effectiveUnit)}
                          tick={AXIS_TICK}
                          stroke="#3a3633"
                          tickLine={false}
                          axisLine={false}
                          width={64}
                        />
                        <Tooltip
                          content={({ active, payload, label }) => (
                            <ExplorerTooltip
                              active={active}
                              label={formatBucketFull(Number(label))}
                              unit={effectiveUnit}
                              payload={payload}
                            />
                          )}
                        />
                        {seriesKeys.map((key, idx) =>
                          hiddenSeries.has(key) ? null : (
                            <Line
                              key={key}
                              type="monotone"
                              dataKey={key}
                              name={key}
                              stroke={CHART_COLORS[idx % CHART_COLORS.length]}
                              strokeWidth={2}
                              dot={mergedRows.length <= 24 ? { r: 2.5 } : false}
                              activeDot={{ r: 4 }}
                              connectNulls
                            />
                          ),
                        )}
                        {exemplarDots.map((dot, idx) => (
                          <ReferenceDot
                            key={`${dot.traceId}-${idx}`}
                            x={dot.ts}
                            y={dot.value}
                            r={4}
                            fill="#e6a647"
                            stroke="#0e0c09"
                            strokeWidth={1.5}
                          />
                        ))}
                      </LineChart>
                    )}
                  </ResponsiveContainer>

                  {/* Interactive Legend Strip */}
                  <div className="mt-3 flex flex-wrap items-center gap-1.5 border-t border-border/60 pt-3">
                    {seriesKeys.map((key, idx) => {
                      const hidden = hiddenSeries.has(key)
                      const color = CHART_COLORS[idx % CHART_COLORS.length]
                      return (
                        <button
                          key={key}
                          type="button"
                          onClick={() => toggleSeries(key)}
                          className={`inline-flex items-center gap-2 rounded-xs border px-2 py-1 text-xs transition-colors ${
                            hidden
                              ? "border-border/50 bg-background/40 text-muted-foreground/50 line-through"
                              : "border-border bg-background text-foreground hover:bg-wash-subtle"
                          }`}
                        >
                          <span
                            className="size-2 shrink-0 rounded-xs"
                            style={{ backgroundColor: color, opacity: hidden ? 0.3 : 1 }}
                          />
                          <span className="max-w-48 truncate font-mono">{key}</span>
                          <span className="font-mono text-[11px] text-muted-foreground">
                            {formatMetricNumber(latestBySeries.get(key), effectiveUnit)}
                          </span>
                        </button>
                      )
                    })}
                  </div>
                </>
              )}
            </div>

            {/* Histogram Bucket Distribution */}
            {selectedMetric.kind === "histogram" && histogramData.length > 0 ? (
              <div className="rounded-md border border-border bg-card p-4">
                <div className="mb-3">
                  <h3 className="text-sm font-semibold text-foreground">Histogram Bucket Distribution</h3>
                  <p className="text-xs text-muted-foreground">
                    Aggregated observation counts across explicit upper bounds
                    {unit ? ` (${unit})` : ""}
                  </p>
                </div>
                <ResponsiveContainer width="100%" height={210}>
                  <BarChart data={histogramData} margin={{ top: 8, right: 16, left: 0, bottom: 0 }}>
                    <CartesianGrid stroke={GRID_STROKE} strokeDasharray="3 3" vertical={false} />
                    <XAxis dataKey="label" tick={AXIS_TICK} stroke="#3a3633" tickLine={false} />
                    <YAxis
                      tickFormatter={(v: number) => formatCompact(v)}
                      tick={AXIS_TICK}
                      stroke="#3a3633"
                      tickLine={false}
                      axisLine={false}
                      width={48}
                    />
                    <Tooltip
                      content={({ active, payload, label }) => {
                        if (!active || !payload?.length) return null
                        const item = payload[0]?.payload as { count: number; share: number } | undefined
                        if (!item) return null
                        return (
                          <div className="rounded-md border border-border bg-popover px-3 py-2 text-xs text-popover-foreground">
                            <div className="mb-1 font-mono font-medium text-foreground">Bucket {String(label)}</div>
                            <div className="text-muted-foreground">
                              Count: <span className="font-mono text-foreground">{item.count.toLocaleString()}</span> (
                              {(item.share * 100).toFixed(1)}%)
                            </div>
                          </div>
                        )
                      }}
                    />
                    <Bar dataKey="count" name="Observations" fill="#5fc3cf" fillOpacity={0.85} radius={[2, 2, 0, 0]} maxBarSize={42} />
                  </BarChart>
                </ResponsiveContainer>
              </div>
            ) : null}

            {/* Exemplars / Linked Traces */}
            {data && data.exemplars.length > 0 ? (
              <div className="overflow-hidden rounded-md border border-border bg-card">
                <div className="flex items-center justify-between border-b border-border/70 px-4 py-2.5">
                  <div>
                    <h3 className="text-sm font-semibold text-foreground">Exemplars &amp; Linked Traces</h3>
                    <p className="text-xs text-muted-foreground">
                      Recent metric samples carrying trace context for drilldown
                    </p>
                  </div>
                  <span className="text-xs text-muted-foreground">{data.exemplars.length} exemplars</span>
                </div>
                <div className="overflow-x-auto">
                  <table className="w-full border-collapse text-left text-xs">
                    <thead>
                      <tr className="border-b border-border/70 bg-muted/50 text-[11px] font-medium tracking-wide text-muted-foreground uppercase">
                        <th className="px-3 py-2">Timestamp</th>
                        <th className="px-3 py-2 text-right">Value</th>
                        <th className="px-3 py-2">Service</th>
                        <th className="px-3 py-2">Trace ID</th>
                        <th className="px-3 py-2">Span ID</th>
                        <th className="px-3 py-2 text-right">Action</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-border/60">
                      {data.exemplars.map((ex, idx) => (
                        <tr key={`${ex.traceId}-${ex.timeNs}-${idx}`} className="hover:bg-wash-subtle">
                          <td className="px-3 py-2 whitespace-nowrap font-mono text-muted-foreground">
                            {formatTime(ex.timeNs)}
                          </td>
                          <td className="px-3 py-2 text-right font-mono font-medium text-warning">
                            {formatMetricNumber(ex.value, unit)}
                          </td>
                          <td className="px-3 py-2 font-mono text-foreground">{ex.serviceName || "unknown"}</td>
                          <td className="max-w-44 truncate px-3 py-2 font-mono text-muted-foreground">{ex.traceId}</td>
                          <td className="px-3 py-2 font-mono text-muted-foreground">{ex.spanId || "—"}</td>
                          <td className="px-3 py-2 text-right">
                            <Link
                              to="/$projectId/traces/$traceId"
                              params={{ projectId, traceId: ex.traceId }}
                              className="inline-flex items-center gap-1 rounded-xs border border-info/40 bg-info/10 px-2 py-0.5 text-[11px] font-medium text-info transition-colors hover:bg-info/20"
                            >
                              View trace
                              <ExternalLink className="size-3" />
                            </Link>
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>
            ) : null}

            {/* Collapsible Raw Samples */}
            <RawSamplesSection
              metricName={selectedMetric.name}
              service={service || undefined}
              open={rawOpen}
              onToggle={() => setRawOpen((v) => !v)}
            />
          </div>
        )}
      </div>
    </div>
  )
}

function RawSamplesSection({
  metricName,
  service,
  open,
  onToggle,
}: {
  metricName: string
  service?: string
  open: boolean
  onToggle: () => void
}) {
  const [expandedRow, setExpandedRow] = useState<number | null>(null)
  const raw = useInfiniteQuery({
    ...metricsQuery({ q: metricName, service, range: "all" }),
    enabled: open,
  })
  const points = (raw.data?.pages.flatMap((p) => p.points) ?? []).filter((p) => p.metricName === metricName)
  const total = raw.data?.pages[0]?.totalCount

  return (
    <div className="overflow-hidden rounded-md border border-border bg-card">
      <button
        type="button"
        onClick={onToggle}
        className="flex w-full items-center justify-between px-4 py-2.5 text-left transition-colors hover:bg-wash-subtle"
      >
        <span className="flex items-center gap-2 text-xs font-semibold text-foreground">
          {open ? <ChevronDown className="size-4 text-muted-foreground" /> : <ChevronRight className="size-4 text-muted-foreground" />}
          Raw Samples
          <span className="font-normal text-muted-foreground">({metricName})</span>
        </span>
        <span className="text-xs text-muted-foreground">
          {open && total !== undefined ? `${points.length} of ${total.toLocaleString()}` : "Click to inspect"}
        </span>
      </button>

      {open ? (
        <div className="border-t border-border/70">
          {raw.isPending ? (
            <div className="grid gap-2 p-3">
              <Skeleton className="h-8 w-full" />
              <Skeleton className="h-8 w-full" />
            </div>
          ) : raw.isError ? (
            <p className="p-4 text-xs text-destructive">{errorMessage(raw.error)}</p>
          ) : points.length === 0 ? (
            <p className="p-4 text-xs text-muted-foreground">No raw samples found.</p>
          ) : (
            <>
              <div className="overflow-x-auto">
                <table className="w-full border-collapse text-left text-xs">
                  <thead>
                    <tr className="border-b border-border/70 bg-muted/50 text-[11px] font-medium tracking-wide text-muted-foreground uppercase">
                      <th className="px-3 py-2">Time</th>
                      <th className="px-3 py-2">Service</th>
                      <th className="px-3 py-2 text-right">Value</th>
                      <th className="px-3 py-2">Attributes</th>
                      <th className="px-3 py-2 text-right">Trace</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-border/60">
                    {points.map((point, idx) => (
                      <RawSampleRow
                        key={`${point.timeNs}-${idx}`}
                        point={point}
                        expanded={expandedRow === idx}
                        onToggle={() => setExpandedRow((prev) => (prev === idx ? null : idx))}
                      />
                    ))}
                  </tbody>
                </table>
              </div>
              {raw.hasNextPage ? (
                <div className="flex justify-end border-t border-border/70 px-4 py-2">
                  <Button
                    type="button"
                    variant="secondary"
                    size="xs"
                    disabled={raw.isFetchingNextPage}
                    onClick={() => void raw.fetchNextPage()}
                  >
                    {raw.isFetchingNextPage ? "Loading…" : "Load more"}
                  </Button>
                </div>
              ) : null}
            </>
          )}
        </div>
      ) : null}
    </div>
  )
}

function RawSampleRow({
  point,
  expanded,
  onToggle,
}: {
  point: MetricPoint
  expanded: boolean
  onToggle: () => void
}) {
  const { projectId } = useParams({ from: "/$projectId" })
  const attrCount = Object.keys(point.attributes ?? {}).length
  return (
    <>
      <tr onClick={onToggle} className="cursor-pointer hover:bg-wash-subtle">
        <td className="px-3 py-2 whitespace-nowrap font-mono text-muted-foreground">{formatTime(point.timeNs)}</td>
        <td className="px-3 py-2 font-mono text-foreground">{point.serviceName || "unknown"}</td>
        <td className="px-3 py-2 text-right font-mono font-medium text-foreground">{formatMetricValue(point)}</td>
        <td className="px-3 py-2 text-muted-foreground">
          {attrCount > 0 ? `${attrCount} ${attrCount === 1 ? "attr" : "attrs"}` : "—"}
        </td>
        <td className="px-3 py-2 text-right">
          {point.traceId ? (
            <Link
              to="/$projectId/traces/$traceId"
              params={{ projectId, traceId: point.traceId }}
              onClick={(e) => e.stopPropagation()}
              className="font-mono text-[11px] text-info hover:underline"
            >
              {point.traceId.slice(0, 10)}…
            </Link>
          ) : (
            <span className="text-muted-foreground">—</span>
          )}
        </td>
      </tr>
      {expanded ? (
        <tr className="bg-background/60">
          <td colSpan={5} className="p-3">
            <AttributeSections attributes={point.attributes} resource={point.resourceAttributes} />
          </td>
        </tr>
      ) : null}
    </>
  )
}

function KindBadge({ kind }: { kind: string }) {
  const lower = kind.toLowerCase()
  const cls =
    lower === "histogram" || lower === "exponential_histogram"
      ? "border-[#5fc3cf]/40 bg-[#5fc3cf]/10 text-[#5fc3cf]"
      : lower === "sum"
        ? "border-[#b29ae8]/40 bg-[#b29ae8]/10 text-[#b29ae8]"
        : "border-[#6fa8dc]/40 bg-[#6fa8dc]/10 text-[#6fa8dc]"
  const label = lower === "exponential_histogram" ? "exp_hist" : lower || "metric"
  return (
    <span className={`shrink-0 rounded-xs border px-1.5 py-0.5 font-mono text-[10px] font-medium uppercase ${cls}`}>
      {label}
    </span>
  )
}

function Sparkline({ values, active }: { values: number[]; active: boolean }) {
  if (values.length === 0) return <span className="h-5 w-16 shrink-0" />
  const width = 68
  const height = 20
  const pad = 2
  const min = Math.min(...values)
  const max = Math.max(...values)
  const span = max - min || 1
  const pts = values.map((v, i) => {
    const x = values.length === 1 ? width / 2 : pad + (i / (values.length - 1)) * (width - pad * 2)
    const y = height - pad - ((v - min) / span) * (height - pad * 2)
    return `${x.toFixed(1)},${y.toFixed(1)}`
  })
  const stroke = active ? "#6fa8dc" : "#4cc59a"
  return (
    <svg width={width} height={height} viewBox={`0 0 ${width} ${height}`} className="shrink-0 overflow-visible">
      {values.length === 1 ? (
        <circle cx={width / 2} cy={height / 2} r={2.2} fill={stroke} />
      ) : (
        <polyline fill="none" stroke={stroke} strokeWidth={1.5} strokeLinejoin="round" strokeLinecap="round" points={pts.join(" ")} />
      )}
    </svg>
  )
}

function MiniStat({ label, value, emphasize = false }: { label: string; value: string; emphasize?: boolean }) {
  return (
    <div className="rounded-md border border-border bg-card px-3 py-2">
      <div className="text-[10px] font-medium tracking-wide text-muted-foreground uppercase">{label}</div>
      <div className={`mt-0.5 truncate font-mono text-sm font-semibold ${emphasize ? "text-info" : "text-foreground"}`}>
        {value}
      </div>
    </div>
  )
}

function ExplorerTooltip({
  active,
  label,
  unit,
  payload,
}: {
  active?: boolean
  label: string
  unit: string
  payload?: ReadonlyArray<{ name?: string | number; value?: string | number | ReadonlyArray<string | number>; color?: string }>
}) {
  if (!active || !payload?.length) return null
  return (
    <div className="rounded-md border border-border bg-popover px-3 py-2 text-xs text-popover-foreground">
      <div className="mb-1.5 border-b border-border/60 pb-1 font-mono text-[11px] text-muted-foreground">{label}</div>
      <div className="grid gap-1">
        {payload.map((entry, idx) => (
          <div key={`${String(entry.name)}-${idx}`} className="flex items-center justify-between gap-4">
            <span className="inline-flex items-center gap-1.5 text-muted-foreground">
              <span className="size-2 rounded-xs" style={{ backgroundColor: entry.color ?? "#6fa8dc" }} />
              <span className="max-w-44 truncate font-mono">{String(entry.name ?? "")}</span>
            </span>
            <span className="font-mono font-medium text-foreground">
              {formatMetricNumber(Number(entry.value), unit)}
            </span>
          </div>
        ))}
      </div>
    </div>
  )
}
