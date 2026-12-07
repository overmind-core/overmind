import { useMemo, useState } from "react";

import {
  Bar,
  BarChart,
  CartesianGrid,
  Cell,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";

import { GraphTooltip } from "@/components/ui/graph-tooltip";
import { seriesColor } from "@/lib/colors";
import type { SignalInsight } from "@/lib/otel-rpc/gen/v1/signals_pb";

const AXIS_TICK = { fill: "var(--muted-foreground)", fontSize: 11 };

type MixSeries = {
  key: string;
  title: string;
  color: string;
  totalCount: bigint;
  affectedTraces: bigint;
};

type MixRow = Record<string, string | number>;

export function SignalMixChart({
  compact = false,
  insights,
  onSelect,
  onSelectDay,
  selectedDay,
  selectedType,
  showSeriesList = true,
  showTitle = true,
}: {
  compact?: boolean;
  insights: SignalInsight[];
  onSelect: (signalType: string) => void;
  onSelectDay?: (day: string, signalType: string) => void;
  selectedDay?: string;
  selectedType: string;
  showSeriesList?: boolean;
  showTitle?: boolean;
}) {
  const { rows, series } = useMemo(() => buildSignalMix(insights), [insights]);
  const [previewType, setPreviewType] = useState("");
  const highlightedType = previewType || selectedType;
  if (rows.length === 0 || series.length === 0) return null;

  return (
    <div className="grid gap-2">
      {showTitle && <h2 className="text-xs text-muted-foreground">Signals by day</h2>}
      <div aria-label="Daily signals by type" className={compact ? "h-24" : "h-44"} role="img">
        <ResponsiveContainer height="100%" width="100%">
          <BarChart
            barCategoryGap="18%"
            data={rows}
            margin={{ bottom: 0, left: 0, right: 4, top: 4 }}
          >
            <CartesianGrid stroke="var(--border)" strokeDasharray="3 3" vertical={false} />
            <XAxis
              axisLine={false}
              dataKey="date"
              minTickGap={28}
              stroke="var(--border)"
              tick={AXIS_TICK}
              tickFormatter={formatDay}
              tickLine={false}
            />
            <YAxis
              allowDecimals={false}
              axisLine={false}
              stroke="var(--border)"
              tick={AXIS_TICK}
              tickFormatter={formatCount}
              tickLine={false}
              width={36}
            />
            <Tooltip
              active={selectedDay ? false : undefined}
              content={({ active, payload, label }) => (
                <GraphTooltip
                  active={active}
                  label={formatDay(typeof label === "string" ? label : "")}
                  payload={tooltipPayload(payload, series)}
                  valueFormatter={(value) => value.toLocaleString()}
                />
              )}
              cursor={{ fill: "var(--wash-raised)" }}
            />
            {series.map((item, index) => {
              const dimmed = highlightedType !== "" && highlightedType !== item.key;
              return (
                <Bar
                  className="cursor-pointer"
                  dataKey={item.key}
                  fill={item.color}
                  fillOpacity={dimmed ? 0.22 : 0.92}
                  isAnimationActive={false}
                  key={item.key}
                  maxBarSize={22}
                  name={item.title}
                  onClick={(data) => {
                    const day = (data.payload as MixRow | undefined)?.date;
                    if (onSelectDay && typeof day === "string") onSelectDay(day, item.key);
                    else onSelect(item.key);
                  }}
                  radius={index === series.length - 1 ? [2, 2, 0, 0] : undefined}
                  stackId="signals"
                >
                  {rows.map((row) => (
                    <Cell
                      fillOpacity={
                        selectedDay && !previewType
                          ? row.date === selectedDay && (!selectedType || item.key === selectedType)
                            ? 1
                            : 0.24
                          : dimmed
                            ? 0.22
                            : 0.92
                      }
                      key={`${row.date}-${item.key}`}
                    />
                  ))}
                </Bar>
              );
            })}
          </BarChart>
        </ResponsiveContainer>
      </div>
      {!compact && showSeriesList && (
        <div
          aria-label="Signal series"
          className="grid gap-x-4 sm:grid-cols-2 xl:grid-cols-3"
          role="group"
        >
          {[...series]
            .sort((a, b) => Number(b.totalCount - a.totalCount))
            .map((item) => {
              const active = selectedType === item.key;
              return (
                <button
                  aria-pressed={active}
                  className={`flex min-w-0 items-center gap-2 border-t border-border/70 px-1 py-2 text-left text-xs transition-colors ${
                    active
                      ? "bg-wash-raised text-foreground"
                      : "text-muted-foreground hover:bg-wash-subtle hover:text-foreground"
                  }`}
                  key={item.key}
                  onBlur={() => setPreviewType("")}
                  onClick={() => onSelect(item.key)}
                  onFocus={() => setPreviewType(item.key)}
                  onMouseEnter={() => setPreviewType(item.key)}
                  onMouseLeave={() => setPreviewType("")}
                  type="button"
                >
                  <span
                    aria-hidden="true"
                    className="size-2 shrink-0 rounded-xs"
                    style={{ backgroundColor: item.color }}
                  />
                  <span className="min-w-0 flex-1 truncate">{item.title}</span>
                  <span className="text-right tabular-nums">
                    <span className="block text-foreground">
                      {item.totalCount.toLocaleString()} events
                    </span>
                    <span className="text-muted-foreground">
                      {item.affectedTraces.toLocaleString()} traces
                    </span>
                  </span>
                </button>
              );
            })}
        </div>
      )}
    </div>
  );
}

function buildSignalMix(insights: SignalInsight[]): { rows: MixRow[]; series: MixSeries[] } {
  const dates = new Set<string>();
  const counts = new Map<string, Map<string, number>>();
  for (const insight of insights) {
    const byDate = new Map<string, number>();
    for (const day of insight.dailyCounts) {
      dates.add(day.date);
      byDate.set(day.date, Number(day.count));
    }
    counts.set(insight.signalType, byDate);
  }

  const series = insights.map((insight) => ({
    affectedTraces: insight.affectedTraces,
    color: seriesColor(
      [...insight.signalType].reduce((hash, char) => (hash * 31 + char.charCodeAt(0)) | 0, 0)
    ),
    key: insight.signalType,
    title: insight.title || insight.signalType,
    totalCount: insight.totalCount,
  }));

  const rows = [...dates].sort().map((date) => {
    const row: MixRow = { date, total: 0 };
    let total = 0;
    for (const item of series) {
      const count = counts.get(item.key)?.get(date) ?? 0;
      row[item.key] = count;
      total += count;
    }
    row.total = total;
    return row;
  });

  return { rows, series };
}

function tooltipPayload(
  payload: ReadonlyArray<{ dataKey?: unknown; value?: unknown }> | undefined,
  series: MixSeries[]
) {
  if (!payload) return [];
  const byKey = new Map(series.map((item) => [item.key, item]));
  const rows: { color: string; dataKey: string; name: string; value: number }[] = [];
  let total = 0;
  for (const entry of payload) {
    const key = String(entry.dataKey ?? "");
    const item = byKey.get(key);
    const count = Number(entry.value ?? 0);
    if (!item || count <= 0) continue;
    total += count;
    rows.push({ color: item.color, dataKey: key, name: item.title, value: count });
  }
  if (rows.length > 1) {
    rows.push({
      color: "var(--muted-foreground)",
      dataKey: "total",
      name: "Total",
      value: total,
    });
  }
  return rows;
}

function formatDay(iso: string): string {
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(iso);
  if (!match) return iso;
  const date = new Date(Date.UTC(Number(match[1]), Number(match[2]) - 1, Number(match[3])));
  if (Number.isNaN(date.getTime())) return iso;
  return date.toLocaleDateString(undefined, { day: "numeric", month: "short", timeZone: "UTC" });
}

function formatCount(value: number): string {
  if (Math.abs(value) >= 1000) return `${(value / 1000).toFixed(value >= 10000 ? 0 : 1)}k`;
  return String(value);
}
