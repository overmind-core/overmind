import { useEffect, useMemo, useState } from "react";

import { useInfiniteQuery, useQuery } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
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
} from "recharts";

import { AttributeSections } from "@/components/otel/span-attributes";
import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import { Input } from "@/components/ui/input";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Skeleton } from "@/components/ui/skeleton";
import { errorMessage } from "@/lib/otel-rpc/error";
import { formatMetricValue, formatTime } from "@/lib/otel-rpc/format";
import type { MetricCatalogEntry, MetricPoint } from "@/lib/otel-rpc/gen/v1/trace_pb";
import type { MetricsSearch } from "@/lib/otel-rpc/page-search";
import { useConsoleProjectId } from "@/lib/otel-rpc/project";
import {
  type MetricsAggregation,
  metricsQuery,
  queryMetricsQuery,
  servicesQuery,
} from "@/lib/otel-rpc/queries";
import {
  CHART_COLORS,
  formatBucketFull,
  formatBucketStep,
  formatBucketTick,
  formatCompact,
  formatMetricNumber,
  METRICS_RANGES,
  nsToMs,
} from "./format";

type ChartStyle = "line" | "area" | "bar";

const AGGREGATIONS: { value: MetricsAggregation; label: string }[] = [
  { label: "avg", value: "avg" },
  { label: "p50", value: "p50" },
  { label: "p95", value: "p95" },
  { label: "p99", value: "p99" },
  { label: "sum", value: "sum" },
  { label: "min", value: "min" },
  { label: "max", value: "max" },
  { label: "count", value: "count" },
];

const CHART_STYLES: { value: ChartStyle; label: string }[] = [
  { label: "Line", value: "line" },
  { label: "Area", value: "area" },
  { label: "Bar", value: "bar" },
];

const AXIS_TICK = { fill: "var(--muted-foreground)", fontSize: 11 };
const GRID_STROKE = "var(--border)";
const EMPTY_CATALOG: MetricCatalogEntry[] = [];
const EMPTY_KEYS: string[] = [];

export function ExplorerTab({
  search,
  update,
}: {
  search: MetricsSearch;
  update: (patch: Partial<MetricsSearch>) => void;
}) {
  const projectId = useConsoleProjectId();
  const service = search.service ?? "";
  const range = search.range ?? "all";
  const aggregation = search.agg ?? "avg";
  const groupBy = search.group ?? "";
  const chartStyle = search.chart ?? "line";
  const selectedName = search.metric ?? "";
  const [catalogQuery, setCatalogQuery] = useState(search.q ?? "");
  const [hiddenSeries, setHiddenSeries] = useState<Set<string>>(() => new Set());
  const [rawOpen, setRawOpen] = useState(false);

  useEffect(() => {
    setCatalogQuery(search.q ?? "");
  }, [search.q]);

  useEffect(() => {
    const handle = window.setTimeout(() => {
      const next = catalogQuery.trim();
      if (next === (search.q ?? "")) return;
      update({ q: next || undefined });
    }, 250);
    return () => window.clearTimeout(handle);
  }, [catalogQuery, search.q, update]);

  const services = useQuery(servicesQuery());
  const explored = useQuery(
    queryMetricsQuery({
      aggregation,
      groupBy: groupBy || undefined,
      metricName: selectedName || undefined,
      range,
      service: service || undefined,
    })
  );

  const data = explored.data;
  const catalog = data?.catalog ?? EMPTY_CATALOG;
  const selectedMetric = data?.selectedMetric;
  const activeMetricName = selectedMetric?.name ?? selectedName;

  const filteredCatalog = useMemo(() => {
    const needle = catalogQuery.trim().toLowerCase();
    if (!needle) return catalog;
    return catalog.filter(
      (entry) =>
        entry.name.toLowerCase().includes(needle) ||
        entry.description.toLowerCase().includes(needle) ||
        entry.unit.toLowerCase().includes(needle) ||
        entry.kind.toLowerCase().includes(needle)
    );
  }, [catalog, catalogQuery]);

  const { mergedRows, seriesKeys, spanMs, latestBySeries } = useMemo(() => {
    const byTs = new Map<number, Record<string, number>>();
    const keys: string[] = [];
    const latest = new Map<string, number>();

    for (const s of data?.series ?? []) {
      keys.push(s.label);
      for (const pt of s.points) {
        const ts = nsToMs(pt.bucketStartNs);
        let row = byTs.get(ts);
        if (!row) {
          row = { ts };
          byTs.set(ts, row);
        }
        row[s.label] = pt.value;
        latest.set(s.label, pt.value);
      }
    }
    const rows = Array.from(byTs.values()).sort((a, b) => (a.ts ?? 0) - (b.ts ?? 0));
    const span = rows.length >= 2 ? (rows[rows.length - 1]?.ts ?? 0) - (rows[0]?.ts ?? 0) : 0;
    return { latestBySeries: latest, mergedRows: rows, seriesKeys: keys, spanMs: span };
  }, [data]);

  const exemplarDots = useMemo(() => {
    if (!data?.exemplars.length || mergedRows.length === 0) return [];
    const bucketMs = Math.max(1, Number(data.bucketSeconds) * 1000);
    const validTs = new Set(mergedRows.map((r) => r.ts));
    const dots: { ts: number; value: number; traceId: string }[] = [];
    for (const ex of data.exemplars) {
      const rawTs = nsToMs(ex.timeNs);
      const snapped = Math.floor(rawTs / bucketMs) * bucketMs;
      if (validTs.has(snapped)) {
        dots.push({ traceId: ex.traceId, ts: snapped, value: ex.value });
      }
    }
    return dots.slice(0, 20);
  }, [data, mergedRows]);

  const histogramData = useMemo(() => {
    const buckets = data?.histogramBuckets ?? [];
    const total = buckets.reduce((acc, b) => acc + Number(b.count), 0);
    return buckets.map((b) => ({
      count: Number(b.count),
      label: b.label,
      share: total > 0 ? Number(b.count) / total : 0,
    }));
  }, [data]);

  const unit = selectedMetric?.unit ?? "";
  const effectiveUnit = aggregation === "count" ? "" : unit;

  function handleSelectMetric(entry: MetricCatalogEntry) {
    update({ group: undefined, metric: entry.name });
    setHiddenSeries(new Set());
    setRawOpen(false);
  }

  function toggleSeries(label: string) {
    setHiddenSeries((prev) => {
      const next = new Set(prev);
      if (next.has(label)) next.delete(label);
      else next.add(label);
      return next;
    });
  }

  const attributeKeys = selectedMetric?.attributeKeys ?? EMPTY_KEYS;
  const groupByOptions = useMemo(() => {
    const opts: { value: string; label: string }[] = [
      { label: "None (overall)", value: "__none__" },
      { label: "service.name", value: "service_name" },
    ];
    for (const key of attributeKeys) {
      if (key !== "service.name" && key !== "service_name") {
        opts.push({ label: key, value: key });
      }
    }
    return opts;
  }, [attributeKeys]);

  return (
    <div className="grid min-h-0 flex-1 grid-cols-1 md:grid-cols-[18rem_minmax(0,1fr)] lg:grid-cols-[19rem_minmax(0,1fr)]">
      {/* Left Catalog Sidebar */}
      <aside className="flex max-h-[36vh] min-h-0 flex-col border-b border-border/70 bg-card md:max-h-none md:border-r md:border-b-0">
        <div className="grid gap-2 border-b border-border/70 p-3">
          <div className="relative">
            <Icon.search className="pointer-events-none absolute top-1/2 left-2.5 size-3.5 -translate-y-1/2 text-muted-foreground" />
            <Input
              className="pl-8 text-xs"
              onChange={(e) => setCatalogQuery(e.target.value)}
              placeholder="Search OTLP metrics…"
              value={catalogQuery}
            />
          </div>
          <Select
            onValueChange={(value) => {
              update({ service: value === "__all__" ? undefined : value });
              setHiddenSeries(new Set());
            }}
            value={service || "__all__"}
          >
            <SelectTrigger className="w-full text-xs">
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

        <div className="flex items-center justify-between border-b border-border/60 px-3 py-1.5 text-xs text-muted-foreground">
          <span>Metric catalog</span>
          <span>{filteredCatalog.length} metrics</span>
        </div>

        {explored.isPending ? (
          <div className="grid gap-2 p-3">
            {Array.from({ length: 6 }, (_, i) => (
              <Skeleton className="h-14 w-full" key={i} />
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
              const active = entry.name === activeMetricName;
              return (
                <li key={entry.name}>
                  <button
                    aria-current={active ? "true" : undefined}
                    className={`flex w-full flex-col gap-1.5 border-l-2 px-3 py-2.5 text-left transition-colors ${
                      active
                        ? "border-l-info bg-wash-raised"
                        : "border-l-transparent hover:bg-wash-subtle"
                    }`}
                    onClick={() => handleSelectMetric(entry)}
                    type="button"
                  >
                    <div className="flex items-center justify-between gap-2">
                      <span
                        className="truncate font-mono text-xs font-medium text-foreground"
                        title={entry.name}
                      >
                        {entry.name}
                      </span>
                      <KindBadge kind={entry.kind} />
                    </div>
                    <div className="flex items-center justify-between gap-2">
                      <div className="flex min-w-0 items-baseline gap-1.5">
                        <span className="font-mono text-xs font-semibold text-foreground">
                          {formatMetricNumber(entry.latestValue, entry.unit)}
                        </span>
                        <span className="truncate text-xs text-muted-foreground">
                          {formatCompact(entry.pointCount)} pts
                        </span>
                      </div>
                      <Sparkline active={active} values={entry.sparkline} />
                    </div>
                  </button>
                </li>
              );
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
            <p className="text-sm font-medium text-foreground">
              No OTLP metrics available in this range
            </p>
            <p className="max-w-md text-xs text-muted-foreground">
              Send OpenTelemetry metrics (Gauge, Sum, or Histogram) to{" "}
              <code className="text-foreground">/api/v1/metrics</code> or switch to the Overview tab
              for span-derived RED &amp; GenAI metrics.
            </p>
          </div>
        ) : (
          <div className="grid gap-4 p-4">
            {/* Metric Header */}
            <div className="flex flex-wrap items-start justify-between gap-3 rounded-md border border-border bg-card p-4">
              <div className="grid gap-1.5">
                <div className="flex flex-wrap items-center gap-2">
                  <h2 className="font-mono text-base font-semibold text-foreground">
                    {selectedMetric.name}
                  </h2>
                  <KindBadge kind={selectedMetric.kind} />
                  {selectedMetric.unit ? (
                    <span className="rounded-xs border border-border bg-background px-1.5 py-0.5 font-mono text-xs text-muted-foreground">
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
                    <span className="text-xs text-muted-foreground">Services:</span>
                    {selectedMetric.services.map((svc) => (
                      <span
                        className="rounded-xs border border-border/70 bg-background px-1.5 py-0.5 font-mono text-xs text-foreground"
                        key={svc}
                      >
                        {svc}
                      </span>
                    ))}
                  </div>
                ) : null}
              </div>

              <Button
                className="gap-1.5 text-xs"
                disabled={explored.isFetching}
                onClick={() => void explored.refetch()}
                size="sm"
                type="button"
                variant="secondary"
              >
                <Icon.refresh className={`size-3.5 ${explored.isFetching ? "" : ""}`} />
                Refresh
              </Button>
            </div>

            {/* Query Toolbar */}
            <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-border bg-card px-3 py-2.5">
              <div className="flex flex-wrap items-center gap-2">
                <label className="flex items-center gap-1.5 text-xs text-muted-foreground">
                  <span>Agg</span>
                  <Select
                    onValueChange={(value) =>
                      update({ agg: value === "avg" ? undefined : (value as MetricsAggregation) })
                    }
                    value={aggregation}
                  >
                    <SelectTrigger className="w-24 font-mono text-xs text-foreground">
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      {AGGREGATIONS.map((agg) => (
                        <SelectItem className="font-mono text-xs" key={agg.value} value={agg.value}>
                          {agg.label}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                </label>

                <label className="flex items-center gap-1.5 text-xs text-muted-foreground">
                  <span>Group by</span>
                  <Select
                    onValueChange={(value) => {
                      update({ group: value === "__none__" ? undefined : value });
                      setHiddenSeries(new Set());
                    }}
                    value={groupBy || "__none__"}
                  >
                    <SelectTrigger className="w-44 font-mono text-xs text-foreground">
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      {groupByOptions.map((opt) => (
                        <SelectItem className="font-mono text-xs" key={opt.value} value={opt.value}>
                          {opt.label}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                </label>

                <div className="inline-flex items-center rounded-sm border border-border bg-background p-0.5">
                  {CHART_STYLES.map((style) => {
                    const active = chartStyle === style.value;
                    return (
                      <button
                        className={`rounded-xs px-2 py-1 text-xs font-medium transition-colors ${
                          active
                            ? "bg-foreground text-background"
                            : "text-muted-foreground hover:bg-wash-subtle hover:text-foreground"
                        }`}
                        key={style.value}
                        onClick={() =>
                          update({ chart: style.value === "line" ? undefined : style.value })
                        }
                        type="button"
                      >
                        {style.label}
                      </button>
                    );
                  })}
                </div>
              </div>

              <div className="inline-flex items-center rounded-sm border border-border bg-background p-0.5">
                {METRICS_RANGES.map((item) => {
                  const active = range === item.value;
                  return (
                    <button
                      className={`rounded-xs px-2 py-1 text-xs font-medium transition-colors ${
                        active
                          ? "bg-foreground text-background"
                          : "text-muted-foreground hover:bg-wash-subtle hover:text-foreground"
                      }`}
                      key={item.value}
                      onClick={() =>
                        update({ range: item.value === "all" ? undefined : item.value })
                      }
                      type="button"
                    >
                      {item.label}
                    </button>
                  );
                })}
              </div>
            </div>

            {/* Summary Stat Strip */}
            {data?.summary ? (
              <div className="grid grid-cols-2 gap-2 sm:grid-cols-4 lg:grid-cols-7">
                <MiniStat
                  emphasize
                  label="Latest"
                  value={formatMetricNumber(data.summary.latest, unit)}
                />
                <MiniStat label="Avg" value={formatMetricNumber(data.summary.avg, unit)} />
                <MiniStat label="P50" value={formatMetricNumber(data.summary.p50, unit)} />
                <MiniStat label="P95" value={formatMetricNumber(data.summary.p95, unit)} />
                <MiniStat label="P99" value={formatMetricNumber(data.summary.p99, unit)} />
                <MiniStat
                  label="Min / Max"
                  value={`${formatMetricNumber(data.summary.min, "")} / ${formatMetricNumber(data.summary.max, unit)}`}
                />
                <MiniStat
                  label="Points"
                  value={Number(data.summary.totalPoints).toLocaleString()}
                />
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
                  <ResponsiveContainer height={280} width="100%">
                    {chartStyle === "bar" ? (
                      <BarChart
                        data={mergedRows}
                        margin={{ bottom: 0, left: 0, right: 16, top: 8 }}
                      >
                        <CartesianGrid
                          stroke={GRID_STROKE}
                          strokeDasharray="3 3"
                          vertical={false}
                        />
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
                          tickFormatter={(v: number) => formatMetricNumber(v, effectiveUnit)}
                          tickLine={false}
                          width={64}
                        />
                        <Tooltip
                          content={({ active, payload, label }) => (
                            <ExplorerTooltip
                              active={active}
                              label={formatBucketFull(Number(label))}
                              payload={payload}
                              unit={effectiveUnit}
                            />
                          )}
                        />
                        {seriesKeys.map((key, idx) =>
                          hiddenSeries.has(key) ? null : (
                            <Bar
                              dataKey={key}
                              fill={CHART_COLORS[idx % CHART_COLORS.length]}
                              fillOpacity={0.85}
                              key={key}
                              maxBarSize={28}
                              name={key}
                              radius={[2, 2, 0, 0]}
                            />
                          )
                        )}
                      </BarChart>
                    ) : chartStyle === "area" ? (
                      <AreaChart
                        data={mergedRows}
                        margin={{ bottom: 0, left: 0, right: 16, top: 8 }}
                      >
                        <CartesianGrid
                          stroke={GRID_STROKE}
                          strokeDasharray="3 3"
                          vertical={false}
                        />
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
                          tickFormatter={(v: number) => formatMetricNumber(v, effectiveUnit)}
                          tickLine={false}
                          width={64}
                        />
                        <Tooltip
                          content={({ active, payload, label }) => (
                            <ExplorerTooltip
                              active={active}
                              label={formatBucketFull(Number(label))}
                              payload={payload}
                              unit={effectiveUnit}
                            />
                          )}
                        />
                        {seriesKeys.map((key, idx) => {
                          if (hiddenSeries.has(key)) return null;
                          const color = CHART_COLORS[idx % CHART_COLORS.length];
                          return (
                            <Area
                              activeDot={{ r: 4 }}
                              connectNulls
                              dataKey={key}
                              dot={mergedRows.length <= 24 ? { r: 2.5 } : false}
                              fill={color}
                              fillOpacity={0.18}
                              key={key}
                              name={key}
                              stroke={color}
                              strokeWidth={1.75}
                              type="monotone"
                            />
                          );
                        })}
                        {exemplarDots.map((dot, idx) => (
                          <ReferenceDot
                            fill="var(--foreground)"
                            key={`${dot.traceId}-${idx}`}
                            r={4}
                            stroke="var(--foreground)"
                            strokeWidth={1.5}
                            x={dot.ts}
                            y={dot.value}
                          />
                        ))}
                      </AreaChart>
                    ) : (
                      <LineChart
                        data={mergedRows}
                        margin={{ bottom: 0, left: 0, right: 16, top: 8 }}
                      >
                        <CartesianGrid
                          stroke={GRID_STROKE}
                          strokeDasharray="3 3"
                          vertical={false}
                        />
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
                          tickFormatter={(v: number) => formatMetricNumber(v, effectiveUnit)}
                          tickLine={false}
                          width={64}
                        />
                        <Tooltip
                          content={({ active, payload, label }) => (
                            <ExplorerTooltip
                              active={active}
                              label={formatBucketFull(Number(label))}
                              payload={payload}
                              unit={effectiveUnit}
                            />
                          )}
                        />
                        {seriesKeys.map((key, idx) =>
                          hiddenSeries.has(key) ? null : (
                            <Line
                              activeDot={{ r: 4 }}
                              connectNulls
                              dataKey={key}
                              dot={mergedRows.length <= 24 ? { r: 2.5 } : false}
                              key={key}
                              name={key}
                              stroke={CHART_COLORS[idx % CHART_COLORS.length]}
                              strokeWidth={2}
                              type="monotone"
                            />
                          )
                        )}
                        {exemplarDots.map((dot, idx) => (
                          <ReferenceDot
                            fill="var(--foreground)"
                            key={`${dot.traceId}-${idx}`}
                            r={4}
                            stroke="var(--foreground)"
                            strokeWidth={1.5}
                            x={dot.ts}
                            y={dot.value}
                          />
                        ))}
                      </LineChart>
                    )}
                  </ResponsiveContainer>

                  {/* Interactive Legend Strip */}
                  <div className="mt-3 flex flex-wrap items-center gap-1.5 border-t border-border/60 pt-3">
                    {seriesKeys.map((key, idx) => {
                      const hidden = hiddenSeries.has(key);
                      const color = CHART_COLORS[idx % CHART_COLORS.length];
                      return (
                        <button
                          className={`inline-flex items-center gap-2 rounded-xs border px-2 py-1 text-xs transition-colors ${
                            hidden
                              ? "border-border/50 bg-background/40 text-muted-foreground/50 line-through"
                              : "border-border bg-background text-foreground hover:bg-wash-subtle"
                          }`}
                          key={key}
                          onClick={() => toggleSeries(key)}
                          type="button"
                        >
                          <span
                            className="size-2 shrink-0 rounded-xs"
                            style={{ backgroundColor: color, opacity: hidden ? 0.3 : 1 }}
                          />
                          <span className="max-w-48 truncate font-mono">{key}</span>
                          <span className="font-mono text-xs text-muted-foreground">
                            {formatMetricNumber(latestBySeries.get(key), effectiveUnit)}
                          </span>
                        </button>
                      );
                    })}
                  </div>
                </>
              )}
            </div>

            {/* Histogram Bucket Distribution */}
            {selectedMetric.kind === "histogram" && histogramData.length > 0 ? (
              <div className="rounded-md border border-border bg-card p-4">
                <div className="mb-3">
                  <h3 className="text-sm font-semibold text-foreground">
                    Histogram Bucket Distribution
                  </h3>
                  <p className="text-xs text-muted-foreground">
                    Aggregated observation counts across explicit upper bounds
                    {unit ? ` (${unit})` : ""}
                  </p>
                </div>
                <ResponsiveContainer height={210} width="100%">
                  <BarChart data={histogramData} margin={{ bottom: 0, left: 0, right: 16, top: 8 }}>
                    <CartesianGrid stroke={GRID_STROKE} strokeDasharray="3 3" vertical={false} />
                    <XAxis
                      dataKey="label"
                      stroke="var(--foreground)"
                      tick={AXIS_TICK}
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
                      content={({ active, payload, label }) => {
                        if (!active || !payload?.length) return null;
                        const item = payload[0]?.payload as
                          | { count: number; share: number }
                          | undefined;
                        if (!item) return null;
                        return (
                          <div className="rounded-md border border-border bg-popover px-3 py-2 text-xs text-popover-foreground">
                            <div className="mb-1 font-mono font-medium text-foreground">
                              Bucket {String(label)}
                            </div>
                            <div className="text-muted-foreground">
                              Count:{" "}
                              <span className="font-mono text-foreground">
                                {item.count.toLocaleString()}
                              </span>{" "}
                              ({(item.share * 100).toFixed(1)}%)
                            </div>
                          </div>
                        );
                      }}
                    />
                    <Bar
                      dataKey="count"
                      fill="var(--foreground)"
                      fillOpacity={0.85}
                      maxBarSize={42}
                      name="Observations"
                      radius={[2, 2, 0, 0]}
                    />
                  </BarChart>
                </ResponsiveContainer>
              </div>
            ) : null}

            {/* Exemplars / Linked Traces */}
            {data && data.exemplars.length > 0 ? (
              <div className="overflow-hidden rounded-md border border-border bg-card">
                <div className="flex items-center justify-between border-b border-border/70 px-4 py-2.5">
                  <div>
                    <h3 className="text-sm font-semibold text-foreground">
                      Exemplars &amp; Linked Traces
                    </h3>
                    <p className="text-xs text-muted-foreground">
                      Recent metric samples carrying trace context for drilldown
                    </p>
                  </div>
                  <span className="text-xs text-muted-foreground">
                    {data.exemplars.length} exemplars
                  </span>
                </div>
                <div className="overflow-x-auto">
                  <table className="w-full border-collapse text-left text-xs">
                    <thead>
                      <tr className="border-b border-border/70 bg-wash-subtle text-xs font-medium  text-muted-foreground ">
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
                        <tr
                          className="hover:bg-wash-subtle"
                          key={`${ex.traceId}-${ex.timeNs}-${idx}`}
                        >
                          <td className="px-3 py-2 whitespace-nowrap font-mono text-muted-foreground">
                            {formatTime(ex.timeNs)}
                          </td>
                          <td className="px-3 py-2 text-right font-mono font-medium text-warning">
                            {formatMetricNumber(ex.value, unit)}
                          </td>
                          <td className="px-3 py-2 font-mono text-foreground">
                            {ex.serviceName || "unknown"}
                          </td>
                          <td className="max-w-44 truncate px-3 py-2 font-mono text-muted-foreground">
                            {ex.traceId}
                          </td>
                          <td className="px-3 py-2 font-mono text-muted-foreground">
                            {ex.spanId || "—"}
                          </td>
                          <td className="px-3 py-2 text-right">
                            <Link
                              className="inline-flex items-center gap-1 rounded-xs border border-info/40 bg-info/10 px-2 py-0.5 text-xs font-medium text-info transition-colors hover:bg-info/20"
                              params={{ traceId: ex.traceId }}
                              search={{ projectId }}
                              to="/observability/$traceId"
                            >
                              View trace
                              <Icon.externalLink className="size-3" />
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
              onToggle={() => setRawOpen((v) => !v)}
              open={rawOpen}
              service={service || undefined}
            />
          </div>
        )}
      </div>
    </div>
  );
}

function RawSamplesSection({
  metricName,
  service,
  open,
  onToggle,
}: {
  metricName: string;
  service?: string;
  open: boolean;
  onToggle: () => void;
}) {
  const [expandedRow, setExpandedRow] = useState<number | null>(null);
  const raw = useInfiniteQuery({
    ...metricsQuery({ q: metricName, range: "all", service }),
    enabled: open,
  });
  const points = (raw.data?.pages.flatMap((p) => p.points) ?? []).filter(
    (p) => p.metricName === metricName
  );
  const total = raw.data?.pages[0]?.totalCount;

  return (
    <div className="overflow-hidden rounded-md border border-border bg-card">
      <button
        className="flex w-full items-center justify-between px-4 py-2.5 text-left transition-colors hover:bg-wash-subtle"
        onClick={onToggle}
        type="button"
      >
        <span className="flex items-center gap-2 text-xs font-semibold text-foreground">
          {open ? (
            <Icon.chevronDown className="size-4 text-muted-foreground" />
          ) : (
            <Icon.chevronRight className="size-4 text-muted-foreground" />
          )}
          Raw Samples
          <span className="font-normal text-muted-foreground">({metricName})</span>
        </span>
        <span className="text-xs text-muted-foreground">
          {open && total !== undefined
            ? `${points.length} of ${total.toLocaleString()}`
            : "Click to inspect"}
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
                    <tr className="border-b border-border/70 bg-wash-subtle text-xs font-medium  text-muted-foreground ">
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
                        expanded={expandedRow === idx}
                        key={`${point.timeNs}-${idx}`}
                        onToggle={() => setExpandedRow((prev) => (prev === idx ? null : idx))}
                        point={point}
                      />
                    ))}
                  </tbody>
                </table>
              </div>
              {raw.hasNextPage ? (
                <div className="flex justify-end border-t border-border/70 px-4 py-2">
                  <Button
                    disabled={raw.isFetchingNextPage}
                    onClick={() => void raw.fetchNextPage()}
                    size="xs"
                    type="button"
                    variant="secondary"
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
  );
}

function RawSampleRow({
  point,
  expanded,
  onToggle,
}: {
  point: MetricPoint;
  expanded: boolean;
  onToggle: () => void;
}) {
  const projectId = useConsoleProjectId();
  const attrCount = Object.keys(point.attributes ?? {}).length;
  return (
    <>
      <tr className="cursor-pointer hover:bg-wash-subtle" onClick={onToggle}>
        <td className="px-3 py-2 whitespace-nowrap font-mono text-muted-foreground">
          {formatTime(point.timeNs)}
        </td>
        <td className="px-3 py-2 font-mono text-foreground">{point.serviceName || "unknown"}</td>
        <td className="px-3 py-2 text-right font-mono font-medium text-foreground">
          {formatMetricValue(point)}
        </td>
        <td className="px-3 py-2 text-muted-foreground">
          {attrCount > 0 ? `${attrCount} ${attrCount === 1 ? "attr" : "attrs"}` : "—"}
        </td>
        <td className="px-3 py-2 text-right">
          {point.traceId ? (
            <Link
              className="font-mono text-xs text-info hover:underline"
              onClick={(e) => e.stopPropagation()}
              params={{ traceId: point.traceId }}
              search={{ projectId }}
              to="/observability/$traceId"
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
          <td className="p-3" colSpan={5}>
            <AttributeSections attributes={point.attributes} resource={point.resourceAttributes} />
          </td>
        </tr>
      ) : null}
    </>
  );
}

function KindBadge({ kind }: { kind: string }) {
  const lower = kind.toLowerCase();
  const cls =
    lower === "histogram" || lower === "exponential_histogram"
      ? "border-border bg-border text-muted-foreground"
      : lower === "sum"
        ? "border-border bg-border text-muted-foreground"
        : "border-border bg-border text-muted-foreground";
  const label = lower === "exponential_histogram" ? "exp_hist" : lower || "metric";
  return (
    <span
      className={`shrink-0 rounded-xs border px-1.5 py-0.5 font-mono text-xs font-medium  ${cls}`}
    >
      {label}
    </span>
  );
}

function Sparkline({ values, active }: { values: number[]; active: boolean }) {
  if (values.length === 0) return <span className="h-5 w-16 shrink-0" />;
  const width = 68;
  const height = 20;
  const pad = 2;
  const min = Math.min(...values);
  const max = Math.max(...values);
  const span = max - min || 1;
  const pts = values.map((v, i) => {
    const x = values.length === 1 ? width / 2 : pad + (i / (values.length - 1)) * (width - pad * 2);
    const y = height - pad - ((v - min) / span) * (height - pad * 2);
    return `${x.toFixed(1)},${y.toFixed(1)}`;
  });
  const stroke = active ? "var(--foreground)" : "var(--foreground)";
  return (
    <svg
      className="shrink-0 overflow-visible"
      height={height}
      viewBox={`0 0 ${width} ${height}`}
      width={width}
    >
      {values.length === 1 ? (
        <circle cx={width / 2} cy={height / 2} fill={stroke} r={2.2} />
      ) : (
        <polyline
          fill="none"
          points={pts.join(" ")}
          stroke={stroke}
          strokeLinecap="round"
          strokeLinejoin="round"
          strokeWidth={1.5}
        />
      )}
    </svg>
  );
}

function MiniStat({
  label,
  value,
  emphasize = false,
}: {
  label: string;
  value: string;
  emphasize?: boolean;
}) {
  return (
    <div className="rounded-md border border-border bg-card px-3 py-2">
      <div className="text-xs font-medium  text-muted-foreground ">{label}</div>
      <div
        className={`mt-0.5 truncate font-mono text-sm font-semibold ${emphasize ? "text-info" : "text-foreground"}`}
      >
        {value}
      </div>
    </div>
  );
}

function ExplorerTooltip({
  active,
  label,
  unit,
  payload,
}: {
  active?: boolean;
  label: string;
  unit: string;
  payload?: ReadonlyArray<{
    name?: string | number;
    value?: string | number | ReadonlyArray<string | number>;
    color?: string;
  }>;
}) {
  if (!active || !payload?.length) return null;
  return (
    <div className="rounded-compact border border-border bg-popover px-3 py-2 text-xs text-popover-foreground">
      <div className="mb-1.5 border-b border-border/60 pb-1 font-mono text-xs text-muted-foreground">
        {label}
      </div>
      <div className="grid gap-1">
        {payload.map((entry, idx) => (
          <div
            className="flex items-center justify-between gap-4"
            key={`${String(entry.name)}-${idx}`}
          >
            <span className="inline-flex items-center gap-1.5 text-muted-foreground">
              <span
                className="size-2 rounded-xs"
                style={{ backgroundColor: entry.color ?? "var(--foreground)" }}
              />
              <span className="max-w-44 truncate font-mono">{String(entry.name ?? "")}</span>
            </span>
            <span className="font-mono font-medium text-foreground">
              {formatMetricNumber(Number(entry.value), unit)}
            </span>
          </div>
        ))}
      </div>
    </div>
  );
}
