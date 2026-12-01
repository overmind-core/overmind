import { useMemo } from "react"
import { useQuery } from "@tanstack/react-query"
import { RefreshCw, X } from "lucide-react"
import {
  Area,
  AreaChart,
  Bar,
  CartesianGrid,
  ComposedChart,
  Line,
  LineChart,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts"

import { Button } from "@/components/ui/button"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import { Skeleton } from "@/components/ui/skeleton"
import { errorMessage } from "@/lib/error"
import { modelsQuery, servicesQuery, telemetryMetricsQuery } from "@/lib/queries"
import type { MetricsSearch } from "@/lib/page-search"
import {
  METRICS_RANGES,
  formatBucketFull,
  formatBucketStep,
  formatBucketTick,
  formatCompact,
  formatDurationMs,
  formatRatePercent,
  formatUsd,
  nsToMs,
} from "./format"

type BucketPoint = {
  ts: number
  spans: number
  traces: number
  errors: number
  p50: number
  p95: number
  p99: number
  inputTokens: number
  outputTokens: number
  costUsd: number | null
}

const AXIS_TICK = { fill: "#a9a39c", fontSize: 11 }
const GRID_STROKE = "#2a2724"

export function OverviewTab({
  search,
  update,
}: {
  search: MetricsSearch
  update: (patch: Partial<MetricsSearch>) => void
}) {
  const service = search.service ?? ""
  const model = search.model ?? ""
  const range = search.range ?? "all"

  const services = useQuery(servicesQuery())
  const models = useQuery(modelsQuery())
  const telemetry = useQuery(
    telemetryMetricsQuery({
      service: service || undefined,
      model: model || undefined,
      range,
    }),
  )

  const data = telemetry.data
  const chartData = useMemo<BucketPoint[]>(() => {
    if (!data) return []
    return data.buckets.map((b) => ({
      ts: nsToMs(b.bucketStartNs),
      spans: Number(b.spanCount),
      traces: Number(b.traceCount),
      errors: Number(b.errorCount),
      p50: b.p50DurationMs,
      p95: b.p95DurationMs,
      p99: b.p99DurationMs,
      inputTokens: Number(b.inputTokens),
      outputTokens: Number(b.outputTokens),
      costUsd: b.costUsd ?? null,
    }))
  }, [data])

  const spanMs = useMemo(() => {
    if (chartData.length < 2) return 0
    return (chartData[chartData.length - 1]?.ts ?? 0) - (chartData[0]?.ts ?? 0)
  }, [chartData])

  const hasMeasuredCost = useMemo(() => chartData.some((b) => b.costUsd !== null), [chartData])
  const hasFilters = Boolean(service || model)

  return (
    <div className="flex min-h-0 flex-1 flex-col overflow-y-auto">
      <div className="sticky top-0 z-10 flex flex-wrap items-center justify-between gap-2 border-b border-border/70 bg-card/95 px-4 py-2.5 backdrop-blur-xs">
        <div className="flex flex-wrap items-center gap-2">
          <Select
            value={service || "__all__"}
            onValueChange={(value) => update({ service: value === "__all__" ? undefined : value })}
          >
            <SelectTrigger className="h-8 w-44 text-xs">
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

          <Select
            value={model || "__all__"}
            onValueChange={(value) => update({ model: value === "__all__" ? undefined : value })}
          >
            <SelectTrigger className="h-8 w-52 text-xs">
              <SelectValue placeholder="All models" />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value="__all__">All models</SelectItem>
              {(models.data?.models ?? []).map((name) => (
                <SelectItem key={name} value={name}>
                  {name}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>

          {hasFilters ? (
            <Button
              type="button"
              variant="ghost"
              size="xs"
              onClick={() => {
                update({ service: undefined, model: undefined })
              }}
              className="h-8 gap-1 text-xs text-muted-foreground hover:text-foreground"
            >
              <X className="size-3.5" />
              Clear
            </Button>
          ) : null}
        </div>

        <div className="flex flex-wrap items-center gap-2">
          {data && data.bucketSeconds > 0n ? (
            <span className="hidden text-xs text-muted-foreground sm:inline">
              {formatBucketStep(data.bucketSeconds)} buckets
            </span>
          ) : null}

          <div className="inline-flex items-center rounded-sm border border-border bg-background p-0.5">
            {METRICS_RANGES.map((item) => {
              const active = range === item.value
              return (
                <button
                  key={item.value}
                  type="button"
                  onClick={() => update({ range: item.value === "all" ? undefined : item.value })}
                  className={`rounded-xs px-2.5 py-1 text-xs font-medium transition-colors ${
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

          <Button
            type="button"
            variant="secondary"
            size="sm"
            onClick={() => void telemetry.refetch()}
            disabled={telemetry.isFetching}
            className="h-8 gap-1.5 text-xs"
          >
            <RefreshCw className={`size-3.5 ${telemetry.isFetching ? "animate-spin" : ""}`} />
            Refresh
          </Button>
        </div>
      </div>

      {telemetry.isPending ? (
        <div className="grid gap-4 p-4">
          <div className="grid grid-cols-2 gap-3 lg:grid-cols-5">
            {Array.from({ length: 5 }, (_, i) => (
              <Skeleton key={i} className="h-24 w-full" />
            ))}
          </div>
          <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
            {Array.from({ length: 4 }, (_, i) => (
              <Skeleton key={i} className="h-64 w-full" />
            ))}
          </div>
        </div>
      ) : telemetry.isError ? (
        <p className="p-6 text-sm text-destructive">{errorMessage(telemetry.error)}</p>
      ) : !data || data.totalSpans === 0n ? (
        <div className="flex flex-1 flex-col items-center justify-center gap-2 p-10 text-center">
          <p className="text-sm font-medium text-foreground">No span telemetry in the selected range</p>
          <p className="text-xs text-muted-foreground">
            Try expanding the time range or clearing active service and model filters.
          </p>
        </div>
      ) : (
        <div className="grid gap-4 p-4">
          {/* Top KPI Strip */}
          <section className="grid grid-cols-2 gap-3 lg:grid-cols-5">
            <KpiCard
              label="Traces & Spans"
              value={formatCompact(data.totalTraces)}
              sub={`${Number(data.totalSpans).toLocaleString()} spans`}
            />
            <KpiCard
              label="Error Rate"
              value={formatRatePercent(data.errorRate)}
              valueClass={
                data.errorRate >= 0.05
                  ? "text-destructive"
                  : data.errorRate > 0
                    ? "text-warning"
                    : "text-success"
              }
              sub={`${Number(data.errorSpans).toLocaleString()} error spans`}
            />
            <KpiCard
              label="Latency (P95)"
              value={formatDurationMs(data.p95DurationMs)}
              sub={`P50 ${formatDurationMs(data.p50DurationMs)} · P99 ${formatDurationMs(data.p99DurationMs)}`}
            />
            <KpiCard
              label="Token Throughput"
              value={formatCompact(data.totalTokens)}
              sub={`In ${formatCompact(data.totalInputTokens)} · Out ${formatCompact(data.totalOutputTokens)}`}
            />
            <KpiCard
              label="Measured Cost"
              value={formatUsd(data.totalCostUsd)}
              sub={
                data.totalCostUsd !== undefined
                  ? `Avg ${formatDurationMs(data.avgDurationMs)} / span`
                  : "No measured cost"
              }
            />
          </section>

          {/* 2x2 Interactive Chart Grid */}
          <section className="grid grid-cols-1 gap-4 lg:grid-cols-2">
            {/* 1. Requests & Errors */}
            <ChartPanel
              title="Requests & Errors"
              subtitle="Spans, traces, and error spans per bucket"
              legend={[
                { label: "Spans", color: "#6fa8dc" },
                { label: "Traces", color: "#5fc3cf" },
                { label: "Errors", color: "#f65d57" },
              ]}
            >
              <ResponsiveContainer width="100%" height={230}>
                <ComposedChart data={chartData} margin={{ top: 8, right: 12, left: 0, bottom: 0 }}>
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
                    tickFormatter={(v: number) => formatCompact(v)}
                    tick={AXIS_TICK}
                    stroke="#3a3633"
                    tickLine={false}
                    axisLine={false}
                    width={44}
                  />
                  <Tooltip
                    content={({ active, payload, label }) => (
                      <ChartTooltip
                        active={active}
                        label={formatBucketFull(Number(label))}
                        rows={
                          payload?.map((entry) => ({
                            label: String(entry.name ?? ""),
                            value: Number(entry.value ?? 0).toLocaleString(),
                            color: String(entry.color ?? "#6fa8dc"),
                          })) ?? []
                        }
                      />
                    )}
                  />
                  <Bar dataKey="spans" name="Spans" fill="#6fa8dc" fillOpacity={0.85} radius={[2, 2, 0, 0]} maxBarSize={24} />
                  <Bar dataKey="errors" name="Errors" fill="#f65d57" radius={[2, 2, 0, 0]} maxBarSize={24} />
                  <Line
                    type="monotone"
                    dataKey="traces"
                    name="Traces"
                    stroke="#5fc3cf"
                    strokeWidth={1.75}
                    dot={false}
                    activeDot={{ r: 3.5 }}
                  />
                </ComposedChart>
              </ResponsiveContainer>
            </ChartPanel>

            {/* 2. Latency Distribution */}
            <ChartPanel
              title="Latency Distribution"
              subtitle="Span duration percentiles (p50 / p95 / p99)"
              legend={[
                { label: "p50", color: "#4cc59a" },
                { label: "p95", color: "#e6a647" },
                { label: "p99", color: "#f65d57" },
              ]}
            >
              <ResponsiveContainer width="100%" height={230}>
                <LineChart data={chartData} margin={{ top: 8, right: 12, left: 0, bottom: 0 }}>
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
                    tickFormatter={(v: number) => formatDurationMs(v)}
                    tick={AXIS_TICK}
                    stroke="#3a3633"
                    tickLine={false}
                    axisLine={false}
                    width={54}
                  />
                  <Tooltip
                    content={({ active, payload, label }) => (
                      <ChartTooltip
                        active={active}
                        label={formatBucketFull(Number(label))}
                        rows={
                          payload?.map((entry) => ({
                            label: String(entry.name ?? ""),
                            value: formatDurationMs(Number(entry.value ?? 0)),
                            color: String(entry.color ?? "#4cc59a"),
                          })) ?? []
                        }
                      />
                    )}
                  />
                  <Line type="monotone" dataKey="p50" name="p50" stroke="#4cc59a" strokeWidth={1.75} dot={false} activeDot={{ r: 3.5 }} />
                  <Line type="monotone" dataKey="p95" name="p95" stroke="#e6a647" strokeWidth={1.75} dot={false} activeDot={{ r: 3.5 }} />
                  <Line type="monotone" dataKey="p99" name="p99" stroke="#f65d57" strokeWidth={1.5} strokeDasharray="4 2" dot={false} activeDot={{ r: 3.5 }} />
                </LineChart>
              </ResponsiveContainer>
            </ChartPanel>

            {/* 3. Tokens Over Time */}
            <ChartPanel
              title="Tokens Over Time"
              subtitle="Stacked input vs output token volume"
              legend={[
                { label: "Input tokens", color: "#6fa8dc" },
                { label: "Output tokens", color: "#b29ae8" },
              ]}
            >
              <ResponsiveContainer width="100%" height={230}>
                <AreaChart data={chartData} margin={{ top: 8, right: 12, left: 0, bottom: 0 }}>
                  <defs>
                    <linearGradient id="tokInputGrad" x1="0" y1="0" x2="0" y2="1">
                      <stop offset="5%" stopColor="#6fa8dc" stopOpacity={0.35} />
                      <stop offset="95%" stopColor="#6fa8dc" stopOpacity={0.02} />
                    </linearGradient>
                    <linearGradient id="tokOutputGrad" x1="0" y1="0" x2="0" y2="1">
                      <stop offset="5%" stopColor="#b29ae8" stopOpacity={0.4} />
                      <stop offset="95%" stopColor="#b29ae8" stopOpacity={0.02} />
                    </linearGradient>
                  </defs>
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
                    tickFormatter={(v: number) => formatCompact(v)}
                    tick={AXIS_TICK}
                    stroke="#3a3633"
                    tickLine={false}
                    axisLine={false}
                    width={48}
                  />
                  <Tooltip
                    content={({ active, payload, label }) => (
                      <ChartTooltip
                        active={active}
                        label={formatBucketFull(Number(label))}
                        rows={
                          payload?.map((entry) => ({
                            label: String(entry.name ?? ""),
                            value: Number(entry.value ?? 0).toLocaleString(),
                            color: String(entry.color ?? "#6fa8dc"),
                          })) ?? []
                        }
                      />
                    )}
                  />
                  <Area
                    type="monotone"
                    dataKey="inputTokens"
                    name="Input tokens"
                    stackId="tokens"
                    stroke="#6fa8dc"
                    fill="url(#tokInputGrad)"
                    strokeWidth={1.75}
                  />
                  <Area
                    type="monotone"
                    dataKey="outputTokens"
                    name="Output tokens"
                    stackId="tokens"
                    stroke="#b29ae8"
                    fill="url(#tokOutputGrad)"
                    strokeWidth={1.75}
                  />
                </AreaChart>
              </ResponsiveContainer>
            </ChartPanel>

            {/* 4. Cost Over Time */}
            <ChartPanel
              title="Cost Over Time"
              subtitle="Measured spend (USD) per bucket"
              legend={hasMeasuredCost ? [{ label: "Cost (USD)", color: "#4cc59a" }] : []}
            >
              {!hasMeasuredCost ? (
                <div className="flex h-[230px] flex-col items-center justify-center gap-1 rounded-sm border border-dashed border-border/60 bg-background/40 text-center">
                  <p className="text-xs font-medium text-muted-foreground">No measured cost in selected range</p>
                  <p className="text-[11px] text-muted-foreground/75">
                    Spans without reported cost stay unknown rather than zero-filled.
                  </p>
                </div>
              ) : (
                <ResponsiveContainer width="100%" height={230}>
                  <AreaChart data={chartData} margin={{ top: 8, right: 12, left: 0, bottom: 0 }}>
                    <defs>
                      <linearGradient id="costUsdGrad" x1="0" y1="0" x2="0" y2="1">
                        <stop offset="5%" stopColor="#4cc59a" stopOpacity={0.35} />
                        <stop offset="95%" stopColor="#4cc59a" stopOpacity={0.02} />
                      </linearGradient>
                    </defs>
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
                      tickFormatter={(v: number) => formatUsd(v)}
                      tick={AXIS_TICK}
                      stroke="#3a3633"
                      tickLine={false}
                      axisLine={false}
                      width={56}
                    />
                    <Tooltip
                      content={({ active, payload, label }) => (
                        <ChartTooltip
                          active={active}
                          label={formatBucketFull(Number(label))}
                          rows={
                            payload?.map((entry) => ({
                              label: String(entry.name ?? ""),
                              value: entry.value === null || entry.value === undefined ? "—" : formatUsd(Number(entry.value)),
                              color: "#4cc59a",
                            })) ?? []
                          }
                        />
                      )}
                    />
                    <Area
                      type="monotone"
                      dataKey="costUsd"
                      name="Cost (USD)"
                      stroke="#4cc59a"
                      fill="url(#costUsdGrad)"
                      strokeWidth={1.75}
                      connectNulls={false}
                    />
                  </AreaChart>
                </ResponsiveContainer>
              )}
            </ChartPanel>
          </section>

          {/* Service & Model Breakdown Tables */}
          <section className="grid grid-cols-1 gap-4 xl:grid-cols-2">
            {/* By Service */}
            <div className="overflow-hidden rounded-md border border-border bg-card">
              <div className="flex items-center justify-between border-b border-border/70 px-4 py-2.5">
                <div>
                  <h3 className="text-sm font-semibold text-foreground">By Service</h3>
                  <p className="text-xs text-muted-foreground">Click a service to filter dashboard</p>
                </div>
                <span className="text-xs text-muted-foreground">{data.byService.length} services</span>
              </div>
              <div className="overflow-x-auto">
                <table className="w-full border-collapse text-left text-xs">
                  <thead>
                    <tr className="border-b border-border/70 bg-muted/50 text-[11px] font-medium tracking-wide text-muted-foreground uppercase">
                      <th className="px-3 py-2">Service</th>
                      <th className="px-2.5 py-2 text-right">Traces</th>
                      <th className="px-2.5 py-2 text-right">Spans</th>
                      <th className="px-2.5 py-2 text-right">Err %</th>
                      <th className="px-2.5 py-2 text-right">P50</th>
                      <th className="px-2.5 py-2 text-right">P95</th>
                      <th className="px-2.5 py-2 text-right">Tokens</th>
                      <th className="px-3 py-2 text-right">Cost</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-border/60">
                    {data.byService.map((row) => {
                      const active = service === row.serviceName && row.serviceName !== ""
                      return (
                        <tr
                          key={row.serviceName || "__unknown__"}
                          onClick={() => {
                            if (!row.serviceName) return
                            update({ service: service === row.serviceName ? undefined : row.serviceName })
                          }}
                          className={`transition-colors ${
                            row.serviceName ? "cursor-pointer" : ""
                          } ${active ? "bg-wash-raised" : "hover:bg-wash-subtle"}`}
                        >
                          <td className="max-w-44 truncate px-3 py-2 font-mono font-medium text-foreground">
                            {row.serviceName || "unknown"}
                          </td>
                          <td className="px-2.5 py-2 text-right text-foreground">{formatCompact(row.traceCount)}</td>
                          <td className="px-2.5 py-2 text-right text-muted-foreground">{formatCompact(row.spanCount)}</td>
                          <td
                            className={`px-2.5 py-2 text-right font-medium ${
                              row.errorRate >= 0.05
                                ? "text-destructive"
                                : row.errorRate > 0
                                  ? "text-warning"
                                  : "text-success"
                            }`}
                          >
                            {formatRatePercent(row.errorRate)}
                          </td>
                          <td className="px-2.5 py-2 text-right text-muted-foreground">
                            {formatDurationMs(row.p50DurationMs)}
                          </td>
                          <td className="px-2.5 py-2 text-right text-foreground">
                            {formatDurationMs(row.p95DurationMs)}
                          </td>
                          <td className="px-2.5 py-2 text-right text-muted-foreground">
                            {row.totalTokens > 0n ? formatCompact(row.totalTokens) : "—"}
                          </td>
                          <td className="px-3 py-2 text-right text-foreground">{formatUsd(row.costUsd)}</td>
                        </tr>
                      )
                    })}
                  </tbody>
                </table>
              </div>
            </div>

            {/* By Model */}
            <div className="overflow-hidden rounded-md border border-border bg-card">
              <div className="flex items-center justify-between border-b border-border/70 px-4 py-2.5">
                <div>
                  <h3 className="text-sm font-semibold text-foreground">By Model</h3>
                  <p className="text-xs text-muted-foreground">Click a model to filter dashboard</p>
                </div>
                <span className="text-xs text-muted-foreground">{data.byModel.length} models</span>
              </div>
              {data.byModel.length === 0 ? (
                <p className="p-6 text-center text-xs text-muted-foreground">No LLM model spans in selected range.</p>
              ) : (
                <div className="overflow-x-auto">
                  <table className="w-full border-collapse text-left text-xs">
                    <thead>
                      <tr className="border-b border-border/70 bg-muted/50 text-[11px] font-medium tracking-wide text-muted-foreground uppercase">
                        <th className="px-3 py-2">Model</th>
                        <th className="px-2.5 py-2 text-right">Calls</th>
                        <th className="px-2.5 py-2 text-right">Err %</th>
                        <th className="px-2.5 py-2 text-right">P50</th>
                        <th className="px-2.5 py-2 text-right">P95</th>
                        <th className="px-2.5 py-2 text-right">In / Out</th>
                        <th className="px-3 py-2 text-right">Cost</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-border/60">
                      {data.byModel.map((row) => {
                        const active = model === row.model
                        const errRate = row.callCount > 0n ? Number(row.errorCount) / Number(row.callCount) : 0
                        return (
                          <tr
                            key={row.model}
                            onClick={() => update({ model: model === row.model ? undefined : row.model })}
                            className={`cursor-pointer transition-colors ${
                              active ? "bg-wash-raised" : "hover:bg-wash-subtle"
                            }`}
                          >
                            <td className="max-w-52 truncate px-3 py-2 font-mono font-medium text-foreground" title={row.model}>
                              {row.model}
                            </td>
                            <td className="px-2.5 py-2 text-right text-foreground">{formatCompact(row.callCount)}</td>
                            <td
                              className={`px-2.5 py-2 text-right font-medium ${
                                errRate >= 0.05
                                  ? "text-destructive"
                                  : errRate > 0
                                    ? "text-warning"
                                    : "text-success"
                              }`}
                            >
                              {formatRatePercent(errRate)}
                            </td>
                            <td className="px-2.5 py-2 text-right text-muted-foreground">
                              {formatDurationMs(row.p50DurationMs)}
                            </td>
                            <td className="px-2.5 py-2 text-right text-foreground">
                              {formatDurationMs(row.p95DurationMs)}
                            </td>
                            <td className="px-2.5 py-2 text-right whitespace-nowrap text-muted-foreground">
                              {formatCompact(row.inputTokens)} / {formatCompact(row.outputTokens)}
                            </td>
                            <td className="px-3 py-2 text-right text-foreground">{formatUsd(row.costUsd)}</td>
                          </tr>
                        )
                      })}
                    </tbody>
                  </table>
                </div>
              )}
            </div>
          </section>
        </div>
      )}
    </div>
  )
}

function KpiCard({
  label,
  value,
  sub,
  valueClass = "text-foreground",
}: {
  label: string
  value: string
  sub: string
  valueClass?: string
}) {
  return (
    <div className="flex flex-col justify-between rounded-md border border-border bg-card px-4 py-3">
      <span className="text-[11px] font-medium tracking-wide text-muted-foreground uppercase">{label}</span>
      <span className={`mt-1.5 text-2xl font-semibold tracking-tight ${valueClass}`}>{value}</span>
      <span className="mt-1 truncate text-xs text-muted-foreground">{sub}</span>
    </div>
  )
}

function ChartPanel({
  title,
  subtitle,
  legend,
  children,
}: {
  title: string
  subtitle: string
  legend: { label: string; color: string }[]
  children: React.ReactNode
}) {
  return (
    <div className="flex flex-col rounded-md border border-border bg-card p-4">
      <div className="mb-3 flex flex-wrap items-start justify-between gap-2">
        <div>
          <h3 className="text-sm font-semibold text-foreground">{title}</h3>
          <p className="text-xs text-muted-foreground">{subtitle}</p>
        </div>
        {legend.length > 0 ? (
          <div className="flex flex-wrap items-center gap-3">
            {legend.map((item) => (
              <span key={item.label} className="inline-flex items-center gap-1.5 text-[11px] text-muted-foreground">
                <span className="size-2 rounded-xs" style={{ backgroundColor: item.color }} />
                {item.label}
              </span>
            ))}
          </div>
        ) : null}
      </div>
      {children}
    </div>
  )
}

function ChartTooltip({
  active,
  label,
  rows,
}: {
  active?: boolean
  label: string
  rows: { label: string; value: string; color: string }[]
}) {
  if (!active || rows.length === 0) return null
  return (
    <div className="rounded-md border border-border bg-popover px-3 py-2 text-xs text-popover-foreground">
      <div className="mb-1.5 border-b border-border/60 pb-1 font-mono text-[11px] text-muted-foreground">{label}</div>
      <div className="grid gap-1">
        {rows.map((row) => (
          <div key={row.label} className="flex items-center justify-between gap-4">
            <span className="inline-flex items-center gap-1.5 text-muted-foreground">
              <span className="size-2 rounded-xs" style={{ backgroundColor: row.color }} />
              {row.label}
            </span>
            <span className="font-mono font-medium text-foreground">{row.value}</span>
          </div>
        ))}
      </div>
    </div>
  )
}
