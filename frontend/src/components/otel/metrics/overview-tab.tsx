import { useMemo } from "react";

import { useQuery } from "@tanstack/react-query";

import { MonitorChartCard } from "@/components/finetuning/monitor-chart-card";
import { ModelProviderChip } from "@/components/model-provider-chip";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Icon } from "@/components/ui/icons";
import { lazyChart } from "@/components/ui/lazy-chart";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import type { GraphSeries } from "@/components/ui/series-chart";
import { Skeleton } from "@/components/ui/skeleton";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { errorMessage } from "@/lib/otel-rpc/error";
import {
  type MetricsRange,
  modelsQuery,
  servicesQuery,
  telemetryMetricsQuery,
} from "@/lib/otel-rpc/queries";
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

export type MetricsSearch = { service?: string; model?: string; range?: MetricsRange };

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

const SeriesChart = lazyChart(
  () => import("@/components/ui/series-chart").then((module) => ({ default: module.SeriesChart })),
  { minHeight: 180 }
);

export function OverviewTab({
  embedded = false,
  search,
  update,
  timeWindow,
}: {
  embedded?: boolean;
  timeWindow?: { startMs: number; endMs: number };
  search: MetricsSearch;
  update: (patch: Partial<MetricsSearch>) => void;
}) {
  const service = search.service ?? "";
  const model = search.model ?? "";
  const range = search.range ?? "all";

  const services = useQuery({ ...servicesQuery(), enabled: !embedded });
  const models = useQuery({ ...modelsQuery(), enabled: !embedded });
  const telemetry = useQuery(
    telemetryMetricsQuery({
      endTimeNs: timeWindow ? BigInt(timeWindow.endMs) * 1_000_000n : undefined,
      model: model || undefined,
      range,
      service: service || undefined,
      startTimeNs: timeWindow ? BigInt(timeWindow.startMs) * 1_000_000n : undefined,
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

  const hasMeasuredCost = useMemo(() => chartData.some((b) => b.costUsd !== null), [chartData]);
  const hasFilters = Boolean(service || model);

  return (
    <div className={embedded ? "" : "flex min-h-0 flex-1 flex-col overflow-y-auto"}>
      {!embedded && (
        <div className="sticky top-0 z-10 flex flex-wrap items-center justify-between gap-2 border-b border-border/70 bg-card px-4 py-2.5">
          <div className="flex flex-wrap items-center gap-2">
            <Select
              onValueChange={(value) =>
                update({ service: value === "__all__" ? undefined : value })
              }
              value={service || "__all__"}
            >
              <SelectTrigger className="w-44 text-xs">
                <SelectValue placeholder="All services" />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value="__all__">All services</SelectItem>
                {(services.data?.serviceNames ?? []).map((name) => (
                  <SelectItem key={name} value={name}>
                    <ModelProviderChip compact model={name} />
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
                    <ModelProviderChip compact model={name} />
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
                    aria-pressed={active}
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
              <Icon.refresh className="size-3.5" />
              Refresh
            </Button>
          </div>
        </div>
      )}

      {telemetry.isPending ? (
        <div className={embedded ? "grid gap-4" : "grid gap-4 p-4"}>
          {!embedded && (
            <div className="grid grid-cols-2 gap-3 lg:grid-cols-5">
              {Array.from({ length: 5 }, (_, i) => (
                <Skeleton className="h-24 w-full" key={i} />
              ))}
            </div>
          )}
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
        <div className={embedded ? "grid gap-4" : "grid gap-4 p-4"}>
          {!embedded && (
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
          )}

          <section className="grid grid-cols-1 gap-x-6 gap-y-5 lg:grid-cols-2">
            <MetricTrend
              axisFormatter={formatCompact}
              data={chartData}
              headline={
                embedded
                  ? {
                      detail: `${Number(data.errorSpans).toLocaleString()} error spans`,
                      label: "Error rate",
                      tone:
                        data.errorRate >= 0.05
                          ? "text-destructive"
                          : data.errorRate > 0
                            ? "text-warning"
                            : "text-success",
                      value: formatRatePercent(data.errorRate),
                    }
                  : undefined
              }
              help="Spans, traces and error spans recorded in each time bucket."
              series={[
                { color: "var(--cat-1)", id: "spans", name: "Spans" },
                { color: "var(--cat-3)", id: "traces", name: "Traces" },
                { color: "var(--destructive)", id: "errors", name: "Errors" },
              ]}
              title="Requests & errors"
              valueFormatter={(value) => value.toLocaleString()}
            />
            <MetricTrend
              data={chartData}
              headline={
                embedded
                  ? {
                      detail: `P50 ${formatDurationMs(data.p50DurationMs)} · P99 ${formatDurationMs(data.p99DurationMs)}`,
                      label: "P95 latency",
                      value: formatDurationMs(data.p95DurationMs),
                    }
                  : undefined
              }
              help="Span duration percentiles in each time bucket: p50, p95 and p99."
              series={[
                { color: "var(--cat-2)", id: "p50", name: "p50" },
                { color: "var(--cat-4)", id: "p95", name: "p95" },
                { color: "var(--cat-5)", id: "p99", name: "p99" },
              ]}
              title="Latency distribution"
              valueFormatter={formatDurationMs}
            />
            <MetricTrend
              axisFormatter={formatCompact}
              data={chartData}
              headline={
                embedded
                  ? {
                      detail: `${formatCompact(data.totalInputTokens)} input · ${formatCompact(data.totalOutputTokens)} output`,
                      label: "Total tokens",
                      value: formatCompact(data.totalTokens),
                    }
                  : undefined
              }
              help="Input and output tokens recorded in each time bucket, shown as separate series."
              series={[
                { color: "var(--cat-1)", id: "inputTokens", name: "Input tokens" },
                { color: "var(--cat-4)", id: "outputTokens", name: "Output tokens" },
              ]}
              title="Tokens over time"
              valueFormatter={(value) => value.toLocaleString()}
            />
            <MetricTrend
              data={hasMeasuredCost ? chartData : []}
              emptyHint="No measured cost in selected range"
              headline={
                embedded
                  ? {
                      detail:
                        data.totalCostUsd !== undefined
                          ? `Avg span duration ${formatDurationMs(data.avgDurationMs)}`
                          : "No measured cost",
                      label: "Measured cost",
                      value: formatUsd(data.totalCostUsd),
                    }
                  : undefined
              }
              help="Measured spend in USD per time bucket. Missing cost measurements remain gaps."
              series={[{ color: "var(--cat-2)", id: "costUsd", name: "Cost (USD)" }]}
              title="Cost over time"
              valueFormatter={formatUsd}
            />
          </section>

          {/* Service & Model Breakdown Tables */}
          <section className="grid grid-cols-1 items-start gap-4 xl:grid-cols-2">
            {/* By Service */}
            <Card className="min-w-0 overflow-hidden">
              <div className="flex items-center justify-between border-b border-border/70 px-4 py-2.5">
                <div>
                  <h3 className="text-sm font-semibold text-foreground">By Service</h3>
                </div>
                <span className="text-xs text-muted-foreground">
                  {data.byService.length} {data.byService.length === 1 ? "service" : "services"}
                </span>
              </div>
              <Table className="text-sm">
                <TableHeader>
                  <TableRow>
                    <TableHead className="px-2 py-1.5">Service</TableHead>
                    <TableHead className="px-2 py-1.5 text-right">Traces</TableHead>
                    <TableHead className="px-2 py-1.5 text-right">Spans</TableHead>
                    <TableHead className="px-2 py-1.5 text-right">Err %</TableHead>
                    <TableHead className="px-2 py-1.5 text-right">P50</TableHead>
                    <TableHead className="px-2 py-1.5 text-right">P95</TableHead>
                    <TableHead className="px-2 py-1.5 text-right">Tokens</TableHead>
                    <TableHead className="px-2 py-1.5 text-right">Cost</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody className="divide-y divide-border/60">
                  {data.byService.map((row) => {
                    const active = service === row.serviceName && row.serviceName !== "";
                    return (
                      <TableRow
                        aria-current={active ? "true" : undefined}
                        className={`focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring/50 ${row.serviceName ? "cursor-pointer" : ""} ${active ? "bg-primary/20 hover:bg-primary/20" : ""}`}
                        key={row.serviceName || "__unknown__"}
                        onClick={
                          row.serviceName
                            ? () => update({ service: active ? undefined : row.serviceName })
                            : undefined
                        }
                        onKeyDown={(event) => {
                          if (row.serviceName && (event.key === "Enter" || event.key === " ")) {
                            event.preventDefault();
                            update({ service: active ? undefined : row.serviceName });
                          }
                        }}
                        tabIndex={row.serviceName ? 0 : undefined}
                      >
                        <TableCell className="max-w-44 truncate px-2 py-1.5 text-foreground">
                          {row.serviceName || "unknown"}
                        </TableCell>
                        <TableCell className="px-2 py-1.5 text-right text-foreground">
                          {formatCompact(row.traceCount)}
                        </TableCell>
                        <TableCell className="px-2 py-1.5 text-right text-muted-foreground">
                          {formatCompact(row.spanCount)}
                        </TableCell>
                        <TableCell
                          className={`px-2 py-1.5 text-right font-medium ${
                            row.errorRate >= 0.05
                              ? "text-destructive"
                              : row.errorRate > 0
                                ? "text-warning"
                                : "text-success"
                          }`}
                        >
                          {formatRatePercent(row.errorRate)}
                        </TableCell>
                        <TableCell className="px-2 py-1.5 text-right text-muted-foreground">
                          {formatDurationMs(row.p50DurationMs)}
                        </TableCell>
                        <TableCell className="px-2 py-1.5 text-right text-foreground">
                          {formatDurationMs(row.p95DurationMs)}
                        </TableCell>
                        <TableCell className="px-2 py-1.5 text-right text-muted-foreground">
                          {row.totalTokens > 0n ? formatCompact(row.totalTokens) : "—"}
                        </TableCell>
                        <TableCell className="px-2 py-1.5 text-right text-foreground">
                          {formatUsd(row.costUsd)}
                        </TableCell>
                      </TableRow>
                    );
                  })}
                </TableBody>
              </Table>
            </Card>

            {/* By Model */}
            <Card className="min-w-0 overflow-hidden">
              <div className="flex items-center justify-between border-b border-border/70 px-4 py-2.5">
                <div>
                  <h3 className="text-sm font-semibold text-foreground">By Model</h3>
                </div>
                <span className="text-xs text-muted-foreground">
                  {data.byModel.length} {data.byModel.length === 1 ? "model" : "models"}
                </span>
              </div>
              {data.byModel.length === 0 ? (
                <p className="p-6 text-center text-xs text-muted-foreground">
                  No LLM model spans in selected range.
                </p>
              ) : (
                <Table className="text-sm">
                  <TableHeader>
                    <TableRow>
                      <TableHead className="px-2 py-1.5">Model</TableHead>
                      <TableHead className="px-2 py-1.5 text-right">Calls</TableHead>
                      <TableHead className="px-2 py-1.5 text-right">Err %</TableHead>
                      <TableHead className="px-2 py-1.5 text-right">P50</TableHead>
                      <TableHead className="px-2 py-1.5 text-right">P95</TableHead>
                      <TableHead className="px-2 py-1.5 text-right">In / Out</TableHead>
                      <TableHead className="px-2 py-1.5 text-right">Cost</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody className="divide-y divide-border/60">
                    {data.byModel.map((row) => {
                      const active = model === row.model;
                      const errRate =
                        row.callCount > 0n ? Number(row.errorCount) / Number(row.callCount) : 0;
                      return (
                        <TableRow
                          aria-current={active ? "true" : undefined}
                          className={`cursor-pointer focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring/50 ${active ? "bg-primary/20 hover:bg-primary/20" : ""}`}
                          key={row.model}
                          onClick={() => update({ model: active ? undefined : row.model })}
                          onKeyDown={(event) => {
                            if (event.key === "Enter" || event.key === " ") {
                              event.preventDefault();
                              update({ model: active ? undefined : row.model });
                            }
                          }}
                          tabIndex={0}
                        >
                          <TableCell
                            className="max-w-52 truncate px-2 py-1.5 text-foreground"
                            title={row.model}
                          >
                            <ModelProviderChip compact model={row.model} showProviderName={false} />
                          </TableCell>
                          <TableCell className="px-2 py-1.5 text-right text-foreground">
                            {formatCompact(row.callCount)}
                          </TableCell>
                          <TableCell
                            className={`px-2 py-1.5 text-right font-medium ${
                              errRate >= 0.05
                                ? "text-destructive"
                                : errRate > 0
                                  ? "text-warning"
                                  : "text-success"
                            }`}
                          >
                            {formatRatePercent(errRate)}
                          </TableCell>
                          <TableCell className="px-2 py-1.5 text-right text-muted-foreground">
                            {formatDurationMs(row.p50DurationMs)}
                          </TableCell>
                          <TableCell className="px-2 py-1.5 text-right text-foreground">
                            {formatDurationMs(row.p95DurationMs)}
                          </TableCell>
                          <TableCell className="px-2 py-1.5 text-right whitespace-nowrap text-muted-foreground">
                            {formatCompact(row.inputTokens)} / {formatCompact(row.outputTokens)}
                          </TableCell>
                          <TableCell className="px-2 py-1.5 text-right text-foreground">
                            {formatUsd(row.costUsd)}
                          </TableCell>
                        </TableRow>
                      );
                    })}
                  </TableBody>
                </Table>
              )}
            </Card>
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
    <Card className="flex flex-col justify-between px-4 py-3">
      <span className="text-xs font-medium  text-muted-foreground ">{label}</span>
      <span className={`mt-1.5 text-2xl font-semibold tracking-tight ${valueClass}`}>{value}</span>
      <span className="mt-1 truncate text-xs text-muted-foreground">{sub}</span>
    </Card>
  );
}

function MetricTrend({
  data,
  title,
  help,
  headline,
  series,
  valueFormatter,
  axisFormatter = valueFormatter,
  emptyHint = "No measurements in selected range",
}: {
  data: BucketPoint[];
  title: string;
  help: string;
  headline?: { label: string; value: string; detail: string; tone?: string };
  series: GraphSeries[];
  valueFormatter: (value: number) => string;
  axisFormatter?: (value: number) => string;
  emptyHint?: string;
}) {
  const spanMs = data.length > 1 ? data[data.length - 1]!.ts - data[0]!.ts : 0;
  return (
    <MonitorChartCard
      emptyHint={emptyHint}
      headerValue={
        headline ? (
          <div className="flex min-w-0 flex-wrap items-baseline justify-end gap-x-2 gap-y-0.5">
            <span className="text-xs text-muted-foreground">{headline.label}</span>
            <span
              className={`text-lg font-semibold tabular-nums ${headline.tone ?? "text-foreground"}`}
            >
              {headline.value}
            </span>
            <span className="text-xs text-muted-foreground">{headline.detail}</span>
          </div>
        ) : undefined
      }
      help={help}
      title={title}
    >
      {data.length > 0 ? (
        <>
          <SeriesChart
            axisFormatter={axisFormatter}
            data={data}
            series={series}
            tooltipLabelFormatter={formatBucketFull}
            valueFormatter={valueFormatter}
            xFormatter={(value) => formatBucketTick(value, spanMs)}
            xKey="ts"
          />
          <div className="flex flex-wrap items-center gap-x-4 gap-y-2 border-t border-border/70 px-3 py-2.5">
            {series.map((item) => (
              <span
                className="inline-flex items-center gap-1.5 text-xs text-muted-foreground"
                key={item.id}
              >
                <span
                  className="size-2 shrink-0 rounded-xs"
                  style={{ backgroundColor: item.color }}
                />
                {item.name}
              </span>
            ))}
          </div>
        </>
      ) : null}
    </MonitorChartCard>
  );
}
