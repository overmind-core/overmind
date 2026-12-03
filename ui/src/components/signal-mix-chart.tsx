import { useMemo } from "react"
import { Bar, BarChart, CartesianGrid, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts"

import type { SignalInsight } from "@/gen/v1/signals_pb"

const SERIES_COLORS = [
  "#6fa8dc",
  "#4cc59a",
  "#5fc3cf",
  "#b29ae8",
  "#e08abf",
  "#e6a647",
  "#f65d57",
  "#a4988b",
]

const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]

const AXIS_TICK = { fill: "#a9a39c", fontSize: 11 }
const GRID_STROKE = "#2a2724"

type MixSeries = {
  key: string
  title: string
  color: string
}

type MixRow = Record<string, string | number>

export function SignalMixChart({
  insights,
  selectedType,
  onSelect,
}: {
  insights: SignalInsight[]
  selectedType: string
  onSelect: (signalType: string) => void
}) {
  const { rows, series } = useMemo(() => buildSignalMix(insights), [insights])
  if (rows.length === 0 || series.length === 0) return null

  return (
    <div className="grid gap-2" aria-label="Daily signals by type">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2 className="text-xs font-medium text-muted-foreground">Signals by day</h2>
        <div className="flex flex-wrap items-center gap-1.5">
          {series.map((item) => {
            const active = selectedType === item.key
            const dimmed = selectedType !== "" && !active
            return (
              <button
                key={item.key}
                type="button"
                aria-pressed={active}
                onClick={() => onSelect(item.key)}
                className={`inline-flex items-center gap-1.5 rounded-xs px-1.5 py-0.5 text-[11px] transition-colors ${
                  active
                    ? "bg-wash-raised text-foreground"
                    : "text-muted-foreground hover:bg-wash-subtle hover:text-foreground"
                } ${dimmed ? "opacity-45" : ""}`}
              >
                <span className="size-2 rounded-xs" style={{ backgroundColor: item.color }} />
                {item.title}
              </button>
            )
          })}
        </div>
      </div>
      <ResponsiveContainer width="100%" height={168}>
        <BarChart data={rows} margin={{ top: 4, right: 4, left: 0, bottom: 0 }} barCategoryGap="18%">
          <CartesianGrid stroke={GRID_STROKE} strokeDasharray="3 3" vertical={false} />
          <XAxis
            dataKey="date"
            tickFormatter={formatDay}
            tick={AXIS_TICK}
            stroke="#3a3633"
            tickLine={false}
            minTickGap={28}
          />
          <YAxis
            allowDecimals={false}
            tickFormatter={(value: number) => formatCount(value)}
            tick={AXIS_TICK}
            stroke="#3a3633"
            tickLine={false}
            axisLine={false}
            width={36}
          />
          <Tooltip
            cursor={{ fill: "#211f1c" }}
            content={({ active, payload, label }) => (
              <MixTooltip
                active={active}
                label={typeof label === "string" ? label : ""}
                rows={tooltipRows(payload, series)}
              />
            )}
          />
          {series.map((item, index) => {
            const dimmed = selectedType !== "" && selectedType !== item.key
            return (
              <Bar
                key={item.key}
                dataKey={item.key}
                name={item.title}
                stackId="signals"
                fill={item.color}
                fillOpacity={dimmed ? 0.22 : 0.92}
                maxBarSize={22}
                radius={index === series.length - 1 ? [2, 2, 0, 0] : undefined}
                onClick={() => onSelect(item.key)}
                className="cursor-pointer"
              />
            )
          })}
        </BarChart>
      </ResponsiveContainer>
    </div>
  )
}

function buildSignalMix(insights: SignalInsight[]): { rows: MixRow[]; series: MixSeries[] } {
  const dates = new Set<string>()
  const counts = new Map<string, Map<string, number>>()
  for (const insight of insights) {
    const byDate = new Map<string, number>()
    for (const day of insight.dailyCounts) {
      dates.add(day.date)
      byDate.set(day.date, Number(day.count))
    }
    counts.set(insight.signalType, byDate)
  }

  const series = insights.map((insight, index) => ({
    key: insight.signalType,
    title: insight.title || insight.signalType,
    color: SERIES_COLORS[index % SERIES_COLORS.length] ?? SERIES_COLORS[0],
  }))

  const rows = [...dates].sort().map((date) => {
    const row: MixRow = { date, total: 0 }
    let total = 0
    for (const item of series) {
      const count = counts.get(item.key)?.get(date) ?? 0
      row[item.key] = count
      total += count
    }
    row.total = total
    return row
  })

  return { rows, series }
}

function tooltipRows(
  payload: ReadonlyArray<{ dataKey?: unknown; value?: unknown }> | undefined,
  series: MixSeries[],
): { label: string; value: string; color: string }[] {
  if (!payload) return []
  const byKey = new Map(series.map((item) => [item.key, item]))
  const rows: { label: string; value: string; color: string }[] = []
  let total = 0
  for (const entry of payload) {
    const key = String(entry.dataKey ?? "")
    const item = byKey.get(key)
    const count = Number(entry.value ?? 0)
    if (!item || count <= 0) continue
    total += count
    rows.push({ label: item.title, value: count.toLocaleString(), color: item.color })
  }
  if (rows.length > 1) {
    rows.push({ label: "Total", value: total.toLocaleString(), color: "#a9a39c" })
  }
  return rows
}

function MixTooltip({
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
      <div className="mb-1.5 border-b border-border/60 pb-1 font-mono text-[11px] text-muted-foreground">
        {formatDay(label)}
      </div>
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

function formatDay(iso: string): string {
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(iso)
  if (!match) return iso
  const month = MONTHS[Number(match[2]) - 1]
  const day = Number(match[3])
  if (!month || !Number.isFinite(day)) return iso
  return `${day} ${month}`
}

function formatCount(value: number): string {
  if (Math.abs(value) >= 1000) return `${(value / 1000).toFixed(value >= 10000 ? 0 : 1)}k`
  return String(value)
}
