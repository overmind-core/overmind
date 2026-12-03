import { useMemo } from "react";

import { useQuery } from "@tanstack/react-query";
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
} from "recharts";

import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Skeleton } from "@/components/ui/skeleton";
import { errorMessage } from "@/lib/otel-rpc/error";
import type { MetricsSearch } from "@/lib/otel-rpc/page-search";
import { modelsQuery, servicesQuery, telemetryMetricsQuery } from "@/lib/otel-rpc/queries";
import {
  formatBucketFull,
  formatBucketStep,
  formatBucketTick,
  formatCompact,
  formatDurationMs,
  formatRatePercent,
  formatUsd,
  METRICS_RANGES,
  nsToMs,
} from "./format";

type BucketPoint = {
  ts: number;
  spans: number;
  traces: number;
  errors: number;
  p50: number;
  p95: number;
  p99: number;
  inputTokens: number;
  outputTokens: number;
  costUsd: number | null;
};

const AXIS_TICK = { fill: "var(--foreground)", fontSize: 11 };
const GRID_STROKE = "var(--foreground)";

export function OverviewTab({
  search,
  update,
}: {
  search: MetricsSearch;
  update: (patch: Partial<MetricsSearch>) => void;
}) {
  const service = search.service ?? "";
  const model = search.model ?? "";
  const range = search.range ?? "all";

  const services = useQuery(servicesQuery());
  const models = useQuery(modelsQuery());
  const telemetry = useQuery(
    telemetryMetricsQuery({
      model: model || undefined,
      range,
      service: service || undefined,
    })
  );

  const data = telemetry.data;
  const chartData = useMemo<BucketPoint[]>(() => {
    if (!data) return [];
    return data.buckets.map((b) => ({
      costUsd: b.costUsd ?? null,
      errors: Number(b.errorCount),
      inputTokens: Number(b.inputTokens),
      outputTokens: Number(b.outputTokens),
      p50: b.p50DurationMs,
      p95: b.p95DurationMs,
      p99: b.p99DurationMs,
      spans: Number(b.spanCount),
      traces: Number(b.traceCount),
      ts: nsToMs(b.bucketStartNs),
    }));
  }, [data]);

  const spanMs = useMemo(() => {
    if (chartData.length < 2) return 0;
    return (chartData[chartData.length - 1]?.ts ?? 0) - (chartData[0]?.ts ?? 0);
  }, [chartData]);

  const hasMeasuredCost = useMemo(() => chartData.some((b) => b.costUsd !== null), [chartData]);
  const hasFilters = Boolean(service || model);

  return (
    <div className="flex min-h-0 flex-1 flex-col overflow-y-auto">
      <div className="sticky top-0 z-10 flex flex-wrap items-center justify-between gap-2 border-b border-border/70 bg-card px-4 py-2.5">
        <div className="flex flex-wrap items-center gap-2">
          <Select
            onValueChange={(value) => update({ service: value === "__all__" ? undefined : value })}
            value={service || "__all__"}
          >
            <SelectTrigger className="w-44 text-xs">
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
            onValueChange={(value) => update({ model: value === "__all__" ? undefined : value })}
            value={model || "__all__"}
          >
            <SelectTrigger className="w-52 text-xs">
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
              className="gap-1 text-xs text-muted-foreground hover:text-foreground"
              onClick={() => {
                update({ model: undefined, service: undefined });
              }}
              size="xs"
              type="button"
              variant="secondary"
            >
              <Icon.close className="size-3.5" />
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
              const active = range === item.value;
              return (
                <button
                  className={`rounded-xs px-2.5 py-1 text-xs font-medium transition-colors ${
                    active
                      ? "bg-foreground text-background"
                      : "text-muted-foreground hover:bg-wash-subtle hover:text-foreground"
                  }`}
                  key={item.value}
                  onClick={() => update({ range: item.value === "all" ? undefined : item.value })}
                  type="button"
                >
                  {item.label}
                </button>
              );
            })}
          </div>

          <Button
            className="gap-1.5 text-xs"
            disabled={telemetry.isFetching}
            onClick={() => void telemetry.refetch()}
            size="sm"
            type="button"
            variant="secondary"
          >
            <Icon.refresh className={`size-3.5 ${telemetry.isFetching ? "" : ""}`} />
            Refresh
          </Button>
        </div>
      </div>

      {telemetry.isPending ? (
        <div className="grid gap-4 p-4">
          <div className="grid grid-cols-2 gap-3 lg:grid-cols-5">
            {Array.from({ length: 5 }, (_, i) => (
              <Skeleton className="h-24 w-full" key={i} />
            ))}
          </div>
          <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
            {Array.from({ length: 4 }, (_, i) => (
              <Skeleton className="h-64 w-full" key={i} />
            ))}
          </div>
        </div>
      ) : telemetry.isError ? (
        <p className="p-6 text-sm text-destructive">{errorMessage(telemetry.error)}</p>
      ) : !data || data.totalSpans === 0n ? (
        <div className="flex flex-1 flex-col items-center justify-center gap-2 p-10 text-center">
          <p className="text-sm font-medium text-foreground">
            No span telemetry in the selected range
          </p>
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
              sub={`${Number(data.totalSpans).toLocaleString()} spans`}
              value={formatCompact(data.totalTraces)}
            />
            <KpiCard
              label="Error Rate"
              sub={`${Number(data.errorSpans).toLocaleString()} error spans`}
              value={formatRatePercent(data.errorRate)}
              valueClass={
                data.errorRate >= 0.05
                  ? "text-destructive"
                  : data.errorRate > 0
                    ? "text-warning"
                    : "text-success"
              }
            />
            <KpiCard
              label="Latency (P95)"
              sub={`P50 ${formatDurationMs(data.p50DurationMs)} · P99 ${formatDurationMs(data.p99DurationMs)}`}
              value={formatDurationMs(data.p95DurationMs)}
            />
            <KpiCard
              label="Token Throughput"
              sub={`In ${formatCompact(data.totalInputTokens)} · Out ${formatCompact(data.totalOutputTokens)}`}
              value={formatCompact(data.totalTokens)}
            />
            <KpiCard
              label="Measured Cost"
              sub={
                data.totalCostUsd !== undefined
                  ? `Avg ${formatDurationMs(data.avgDurationMs)} / span`
                  : "No measured cost"
              }
              value={formatUsd(data.totalCostUsd)}
            />
          </section>

          {/* 2x2 Interactive Chart Grid */}
          <section className="grid grid-cols-1 gap-4 lg:grid-cols-2">
            {/* 1. Requests & Errors */}
            <ChartPanel
              legend={[
                { color: "var(--foreground)", label: "Spans" },
                { color: "var(--foreground)", label: "Traces" },
                { color: "var(--foreground)", label: "Errors" },
              ]}
              subtitle="Spans, traces, and error spans per bucket"
              title="Requests & Errors"
            >
              <ResponsiveContainer height={230} width="100%">
                <ComposedChart data={chartData} margin={{ bottom: 0, left: 0, right: 12, top: 8 }}>
                  <CartesianGrid stroke={GRID_STROKE} strokeDasharray="3 3" vertical={false} />
                  <XAxis
                    dataKey="ts"
                    minTickGap={32}
                    stroke="var(--foreground)"
                    tick={AXIS_TICK}
                    tickFormatter={(v: number) => formatBucketTick(v, spanMs)}
                    tickLine={false}
                  />
                  <YAxis
                    axisLine={false}
                    stroke="var(--foreground)"
                    tick={AXIS_TICK}
                    tickFormatter={(v: number) => formatCompact(v)}
                    tickLine={false}
                    width={44}
                  />
                  <Tooltip
                    content={({ active, payload, label }) => (
                      <ChartTooltip
                        active={active}
                        label={formatBucketFull(Number(label))}
                        rows={
                          payload?.map((entry) => ({
                            color: String(entry.color ?? "var(--foreground)"),
                            label: String(entry.name ?? ""),
                            value: Number(entry.value ?? 0).toLocaleString(),
                          })) ?? []
                        }
                      />
                    )}
                  />
                  <Bar
                    dataKey="spans"
                    fill="var(--foreground)"
                    fillOpacity={0.85}
                    maxBarSize={24}
                    name="Spans"
                    radius={[2, 2, 0, 0]}
                  />
                  <Bar
                    dataKey="errors"
                    fill="var(--foreground)"
                    maxBarSize={24}
                    name="Errors"
                    radius={[2, 2, 0, 0]}
                  />
                  <Line
                    activeDot={{ r: 3.5 }}
                    dataKey="traces"
                    dot={false}
                    name="Traces"
                    stroke="var(--foreground)"
                    strokeWidth={1.75}
                    type="monotone"
                  />
                </ComposedChart>
              </ResponsiveContainer>
            </ChartPanel>

            {/* 2. Latency Distribution */}
            <ChartPanel
              legend={[
                { color: "var(--foreground)", label: "p50" },
                { color: "var(--foreground)", label: "p95" },
                { color: "var(--foreground)", label: "p99" },
              ]}
              subtitle="Span duration percentiles (p50 / p95 / p99)"
              title="Latency Distribution"
            >
              <ResponsiveContainer height={230} width="100%">
                <LineChart data={chartData} margin={{ bottom: 0, left: 0, right: 12, top: 8 }}>
                  <CartesianGrid stroke={GRID_STROKE} strokeDasharray="3 3" vertical={false} />
                  <XAxis
                    dataKey="ts"
                    minTickGap={32}
                    stroke="var(--foreground)"
                    tick={AXIS_TICK}
                    tickFormatter={(v: number) => formatBucketTick(v, spanMs)}
                    tickLine={false}
                  />
                  <YAxis
                    axisLine={false}
                    stroke="var(--foreground)"
                    tick={AXIS_TICK}
                    tickFormatter={(v: number) => formatDurationMs(v)}
                    tickLine={false}
                    width={54}
                  />
                  <Tooltip
                    content={({ active, payload, label }) => (
                      <ChartTooltip
                        active={active}
                        label={formatBucketFull(Number(label))}
                        rows={
                          payload?.map((entry) => ({
                            color: String(entry.color ?? "var(--foreground)"),
                            label: String(entry.name ?? ""),
                            value: formatDurationMs(Number(entry.value ?? 0)),
                          })) ?? []
                        }
                      />
                    )}
                  />
                  <Line
                    activeDot={{ r: 3.5 }}
                    dataKey="p50"
                    dot={false}
                    name="p50"
                    stroke="var(--foreground)"
                    strokeWidth={1.75}
                    type="monotone"
                  />
                  <Line
                    activeDot={{ r: 3.5 }}
                    dataKey="p95"
                    dot={false}
                    name="p95"
                    stroke="var(--foreground)"
                    strokeWidth={1.75}
                    type="monotone"
                  />
                  <Line
                    activeDot={{ r: 3.5 }}
                    dataKey="p99"
                    dot={false}
                    name="p99"
                    stroke="var(--foreground)"
                    strokeDasharray="4 2"
                    strokeWidth={1.5}
                    type="monotone"
                  />
                </LineChart>
              </ResponsiveContainer>
            </ChartPanel>

            {/* 3. Tokens Over Time */}
            <ChartPanel
              legend={[
                { color: "var(--foreground)", label: "Input tokens" },
                { color: "var(--foreground)", label: "Output tokens" },
              ]}
              subtitle="Stacked input vs output token volume"
              title="Tokens Over Time"
            >
              <ResponsiveContainer height={230} width="100%">
                <AreaChart data={chartData} margin={{ bottom: 0, left: 0, right: 12, top: 8 }}>
                  <defs>
                    <linearGradient id="tokInputGrad" x1="0" x2="0" y1="0" y2="1">
                      <stop offset="5%" stopColor="var(--foreground)" stopOpacity={0.35} />
                      <stop offset="95%" stopColor="var(--foreground)" stopOpacity={0.02} />
                    </linearGradient>
                    <linearGradient id="tokOutputGrad" x1="0" x2="0" y1="0" y2="1">
                      <stop offset="5%" stopColor="var(--foreground)" stopOpacity={0.4} />
                      <stop offset="95%" stopColor="var(--foreground)" stopOpacity={0.02} />
                    </linearGradient>
                  </defs>
                  <CartesianGrid stroke={GRID_STROKE} strokeDasharray="3 3" vertical={false} />
                  <XAxis
                    dataKey="ts"
                    minTickGap={32}
                    stroke="var(--foreground)"
                    tick={AXIS_TICK}
                    tickFormatter={(v: number) => formatBucketTick(v, spanMs)}
                    tickLine={false}
                  />
                  <YAxis
                    axisLine={false}
                    stroke="var(--foreground)"
                    tick={AXIS_TICK}
                    tickFormatter={(v: number) => formatCompact(v)}
                    tickLine={false}
                    width={48}
                  />
                  <Tooltip
                    content={({ active, payload, label }) => (
                      <ChartTooltip
                        active={active}
                        label={formatBucketFull(Number(label))}
                        rows={
                          payload?.map((entry) => ({
                            color: String(entry.color ?? "var(--foreground)"),
                            label: String(entry.name ?? ""),
                            value: Number(entry.value ?? 0).toLocaleString(),
                          })) ?? []
                        }
                      />
                    )}
                  />
                  <Area
                    dataKey="inputTokens"
                    fill="url(#tokInputGrad)"
                    name="Input tokens"
                    stackId="tokens"
                    stroke="var(--foreground)"
                    strokeWidth={1.75}
                    type="monotone"
                  />
                  <Area
                    dataKey="outputTokens"
                    fill="url(#tokOutputGrad)"
                    name="Output tokens"
                    stackId="tokens"
                    stroke="var(--foreground)"
                    strokeWidth={1.75}
                    type="monotone"
                  />
                </AreaChart>
              </ResponsiveContainer>
            </ChartPanel>

            {/* 4. Cost Over Time */}
            <ChartPanel
              legend={hasMeasuredCost ? [{ color: "var(--foreground)", label: "Cost (USD)" }] : []}
              subtitle="Measured spend (USD) per bucket"
              title="Cost Over Time"
            >
              {!hasMeasuredCost ? (
                <div className="flex h-[230px] flex-col items-center justify-center gap-1 rounded-sm border border-dashed border-border/60 bg-background/40 text-center">
                  <p className="text-xs font-medium text-muted-foreground">
                    No measured cost in selected range
                  </p>
                  <p className="text-xs text-muted-foreground/75">
                    Spans without reported cost stay unknown rather than zero-filled.
                  </p>
                </div>
              ) : (
                <ResponsiveContainer height={230} width="100%">
                  <AreaChart data={chartData} margin={{ bottom: 0, left: 0, right: 12, top: 8 }}>
                    <defs>
                      <linearGradient id="costUsdGrad" x1="0" x2="0" y1="0" y2="1">
                        <stop offset="5%" stopColor="var(--foreground)" stopOpacity={0.35} />
                        <stop offset="95%" stopColor="var(--foreground)" stopOpacity={0.02} />
                      </linearGradient>
                    </defs>
                    <CartesianGrid stroke={GRID_STROKE} strokeDasharray="3 3" vertical={false} />
                    <XAxis
                      dataKey="ts"
                      minTickGap={32}
                      stroke="var(--foreground)"
                      tick={AXIS_TICK}
                      tickFormatter={(v: number) => formatBucketTick(v, spanMs)}
                      tickLine={false}
                    />
                    <YAxis
                      axisLine={false}
                      stroke="var(--foreground)"
                      tick={AXIS_TICK}
                      tickFormatter={(v: number) => formatUsd(v)}
                      tickLine={false}
                      width={56}
                    />
                    <Tooltip
                      content={({ active, payload, label }) => (
                        <ChartTooltip
                          active={active}
                          label={formatBucketFull(Number(label))}
                          rows={
                            payload?.map((entry) => ({
                              color: "var(--foreground)",
                              label: String(entry.name ?? ""),
                              value:
                                entry.value === null || entry.value === undefined
                                  ? "—"
                                  : formatUsd(Number(entry.value)),
                            })) ?? []
                          }
                        />
                      )}
                    />
                    <Area
                      connectNulls={false}
                      dataKey="costUsd"
                      fill="url(#costUsdGrad)"
                      name="Cost (USD)"
                      stroke="var(--foreground)"
                      strokeWidth={1.75}
                      type="monotone"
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
                  <p className="text-xs text-muted-foreground">
                    Click a service to filter dashboard
                  </p>
                </div>
                <span className="text-xs text-muted-foreground">
                  {data.byService.length} services
                </span>
              </div>
              <div className="overflow-x-auto">
                <table className="w-full border-collapse text-left text-xs">
                  <thead>
                    <tr className="border-b border-border/70 bg-wash-subtle text-xs font-medium  text-muted-foreground ">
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
                      const active = service === row.serviceName && row.serviceName !== "";
                      return (
                        <tr
                          className={`transition-colors ${
                            row.serviceName ? "cursor-pointer" : ""
                          } ${active ? "bg-wash-raised" : "hover:bg-wash-subtle"}`}
                          key={row.serviceName || "__unknown__"}
                          onClick={() => {
                            if (!row.serviceName) return;
                            update({
                              service: service === row.serviceName ? undefined : row.serviceName,
                            });
                          }}
                        >
                          <td className="max-w-44 truncate px-3 py-2 font-mono font-medium text-foreground">
                            {row.serviceName || "unknown"}
                          </td>
                          <td className="px-2.5 py-2 text-right text-foreground">
                            {formatCompact(row.traceCount)}
                          </td>
                          <td className="px-2.5 py-2 text-right text-muted-foreground">
                            {formatCompact(row.spanCount)}
                          </td>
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
                          <td className="px-3 py-2 text-right text-foreground">
                            {formatUsd(row.costUsd)}
                          </td>
                        </tr>
                      );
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
                <p className="p-6 text-center text-xs text-muted-foreground">
                  No LLM model spans in selected range.
                </p>
              ) : (
                <div className="overflow-x-auto">
                  <table className="w-full border-collapse text-left text-xs">
                    <thead>
                      <tr className="border-b border-border/70 bg-wash-subtle text-xs font-medium  text-muted-foreground ">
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
                        const active = model === row.model;
                        const errRate =
                          row.callCount > 0n ? Number(row.errorCount) / Number(row.callCount) : 0;
                        return (
                          <tr
                            className={`cursor-pointer transition-colors ${
                              active ? "bg-wash-raised" : "hover:bg-wash-subtle"
                            }`}
                            key={row.model}
                            onClick={() =>
                              update({ model: model === row.model ? undefined : row.model })
                            }
                          >
                            <td
                              className="max-w-52 truncate px-3 py-2 font-mono font-medium text-foreground"
                              title={row.model}
                            >
                              {row.model}
                            </td>
                            <td className="px-2.5 py-2 text-right text-foreground">
                              {formatCompact(row.callCount)}
                            </td>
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
                            <td className="px-3 py-2 text-right text-foreground">
                              {formatUsd(row.costUsd)}
                            </td>
                          </tr>
                        );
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
  );
}

function KpiCard({
  label,
  value,
  sub,
  valueClass = "text-foreground",
}: {
  label: string;
  value: string;
  sub: string;
  valueClass?: string;
}) {
  return (
    <div className="flex flex-col justify-between rounded-md border border-border bg-card px-4 py-3">
      <span className="text-xs font-medium  text-muted-foreground ">{label}</span>
      <span className={`mt-1.5 text-2xl font-semibold tracking-tight ${valueClass}`}>{value}</span>
      <span className="mt-1 truncate text-xs text-muted-foreground">{sub}</span>
    </div>
  );
}

function ChartPanel({
  title,
  subtitle,
  legend,
  children,
}: {
  title: string;
  subtitle: string;
  legend: { label: string; color: string }[];
  children: React.ReactNode;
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
              <span
                className="inline-flex items-center gap-1.5 text-xs text-muted-foreground"
                key={item.label}
              >
                <span className="size-2 rounded-xs" style={{ backgroundColor: item.color }} />
                {item.label}
              </span>
            ))}
          </div>
        ) : null}
      </div>
      {children}
    </div>
  );
}

function ChartTooltip({
  active,
  label,
  rows,
}: {
  active?: boolean;
  label: string;
  rows: { label: string; value: string; color: string }[];
}) {
  if (!active || rows.length === 0) return null;
  return (
    <div className="rounded-md border border-border bg-popover px-3 py-2 text-xs text-popover-foreground">
      <div className="mb-1.5 border-b border-border/60 pb-1 font-mono text-xs text-muted-foreground">
        {label}
      </div>
      <div className="grid gap-1">
        {rows.map((row) => (
          <div className="flex items-center justify-between gap-4" key={row.label}>
            <span className="inline-flex items-center gap-1.5 text-muted-foreground">
              <span className="size-2 rounded-xs" style={{ backgroundColor: row.color }} />
              {row.label}
            </span>
            <span className="font-mono font-medium text-foreground">{row.value}</span>
          </div>
        ))}
      </div>
    </div>
  );
}
