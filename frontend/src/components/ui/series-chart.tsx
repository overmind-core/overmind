import {
  CartesianGrid,
  Line,
  LineChart,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";

import { GraphTooltip } from "@/components/ui/graph-tooltip";

export type GraphSeries = { id: string; name: string; color: string; dash?: string };

export function SeriesChart({
  data,
  series,
  xKey,
  xFormatter,
  tooltipLabelFormatter = xFormatter,
  valueFormatter,
  axisFormatter = valueFormatter,
  xTicks,
  height = 180,
  connectNulls = false,
  tooltipSeriesIds,
}: {
  data: Record<string, number | null>[];
  series: GraphSeries[];
  xKey: string;
  xFormatter: (value: number) => string;
  tooltipLabelFormatter?: (value: number) => string;
  valueFormatter: (value: number) => string;
  axisFormatter?: (value: number) => string;
  xTicks?: number[];
  height?: number;
  connectNulls?: boolean;
  tooltipSeriesIds?: string[];
}) {
  const rows = data.filter((row) => typeof row[xKey] === "number" && Number.isFinite(row[xKey]));
  const drawn = series
    .map((item) => ({
      ...item,
      count: rows.filter((row) => typeof row[item.id] === "number" && Number.isFinite(row[item.id]))
        .length,
    }))
    .filter((item) => item.count > 0);
  if (rows.length === 0 || drawn.length === 0) return null;
  let low = 0;
  let high = 0;
  for (const row of rows)
    for (const item of drawn) {
      const value = row[item.id];
      if (typeof value === "number" && Number.isFinite(value)) {
        low = Math.min(low, value);
        high = Math.max(high, value);
      }
    }
  const first = rows[0]![xKey] as number;
  const last = rows[rows.length - 1]![xKey] as number;
  const upper = low === 0 && high === 0 ? 1 : high;
  const labelClass =
    "pointer-events-none absolute left-3 bg-card/90 px-1 font-mono text-xs tabular-nums text-muted-foreground";
  return (
    <div className="relative min-w-0">
      <ResponsiveContainer height={height} width="100%">
        <LineChart data={rows} margin={{ bottom: 0, left: 0, right: 0, top: 0 }}>
          <CartesianGrid
            className="stroke-border/60"
            strokeDasharray="3 3"
            syncWithTicks
            vertical={first !== last}
          />
          <XAxis
            dataKey={xKey}
            domain={first === last ? [first - 1, last + 1] : [first, last]}
            hide
            interval={0}
            ticks={xTicks}
            type="number"
          />
          <YAxis domain={[low, upper]} hide interval={0} tickCount={5} />
          <Tooltip
            content={({ active, payload, label }) => (
              <GraphTooltip
                active={active}
                label={tooltipLabelFormatter(Number(label))}
                payload={
                  tooltipSeriesIds
                    ? payload?.filter((item) => tooltipSeriesIds.includes(String(item.dataKey)))
                    : payload
                }
                valueFormatter={valueFormatter}
              />
            )}
          />
          {drawn.map((item) => (
            <Line
              connectNulls={connectNulls}
              dataKey={item.id}
              dot={item.count === 1 ? { fill: item.color, r: 3, strokeWidth: 0 } : false}
              isAnimationActive={false}
              key={item.id}
              name={item.name}
              stroke={item.color}
              strokeDasharray={item.dash}
              strokeWidth={1.5}
              type="linear"
            />
          ))}
        </LineChart>
      </ResponsiveContainer>
      <span className={`${labelClass} top-2`}>{axisFormatter(upper)}</span>
      {low < 0 && <span className={`${labelClass} bottom-8`}>{axisFormatter(low)}</span>}
      <div className="pointer-events-none absolute inset-x-3 bottom-2 flex justify-between font-mono text-xs tabular-nums text-muted-foreground">
        <span className="bg-card/90 px-1">{xFormatter(first)}</span>
        {last !== first && <span className="bg-card/90 px-1">{xFormatter(last)}</span>}
      </div>
    </div>
  );
}
