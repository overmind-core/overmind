import { useMemo } from "react";

import { Bar, BarChart, CartesianGrid, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";

import { GraphTooltip } from "@/components/ui/graph-tooltip";
import { seriesColor } from "@/lib/colors";
import type { SignalInsight } from "@/lib/otel-rpc/gen/v1/signals_pb";

const AXIS_TICK = { fill: "var(--muted-foreground)", fontSize: 11 };

type MixSeries = {
  key: string;
  title: string;
  color: string;
};

type MixRow = Record<string, string | number>;

export function SignalMixChart({
  insights,
  onSelect,
  selectedType,
}: {
  insights: SignalInsight[];
  onSelect: (signalType: string) => void;
  selectedType: string;
}) {
  const { rows, series } = useMemo(() => buildSignalMix(insights), [insights]);
  if (rows.length === 0 || series.length === 0) return null;

  return (
    <div className="grid gap-2">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2 className="text-xs text-muted-foreground">Signals by day</h2>
        <div className="flex flex-wrap items-center gap-1.5">
          {series.map((item) => {
            const active = selectedType === item.key;
            const dimmed = selectedType !== "" && !active;
            return (
              <button
                aria-pressed={active}
                className={`inline-flex items-center gap-1.5 rounded-sm px-1.5 py-0.5 text-xs transition-colors ${
                  active
                    ? "bg-wash-raised text-foreground"
                    : "text-muted-foreground hover:bg-wash-subtle hover:text-foreground"
                } ${dimmed ? "opacity-45" : ""}`}
                key={item.key}
                onClick={() => onSelect(item.key)}
                type="button"
              >
                <span className="size-2 rounded-xs" style={{ backgroundColor: item.color }} />
                {item.title}
              </button>
            );
          })}
        </div>
      </div>
      <div aria-label="Daily signals by type" className="h-44" role="img">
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
              const dimmed = selectedType !== "" && selectedType !== item.key;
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
                  onClick={() => onSelect(item.key)}
                  radius={index === series.length - 1 ? [2, 2, 0, 0] : undefined}
                  stackId="signals"
                />
              );
            })}
          </BarChart>
        </ResponsiveContainer>
      </div>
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

  const series = insights.map((insight, index) => ({
    color: seriesColor(index),
    key: insight.signalType,
    title: insight.title || insight.signalType,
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
