// Adapted from https://www.aisdkagents.com/ai-components/spend-breakdown.
import {
  type KeyboardEvent,
  type ReactNode,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
} from "react";

import { Button } from "@/components/ui/button";
import { ButtonGroup } from "@/components/ui/button-group";
import { Icon } from "@/components/ui/icons";
import { Skeleton } from "@/components/ui/skeleton";
import { seriesColor } from "@/lib/colors";
import type { SignalInsight } from "@/lib/otel-rpc/gen/v1/signals_pb";
import { cn } from "@/lib/utils";

const PLOT_HEIGHT = 132;
const AXIS_HEIGHT = 20;
const DRAW_EASE = "cubic-bezier(0.2, 0, 0, 1)";
const FOCUS_CLASS = "focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none";
const ENTER_CLASS =
  "animate-in fade-in-0 slide-in-from-bottom-2 fill-mode-both duration-300 ease-out motion-reduce:animate-none";
const CHIP_CLASS = cn(
  "platform-chip inline-flex h-8 max-w-60 flex-none cursor-pointer items-stretch overflow-hidden rounded-sm border border-border bg-card p-0 text-xs transition-colors duration-150 ease-out hover:bg-wash-subtle motion-reduce:transition-none",
  FOCUS_CLASS,
  "focus-visible:ring-inset"
);
const formatCount = (value: number) => value.toLocaleString();
const formatDay = (value: string) =>
  new Date(`${value}T00:00:00Z`).toLocaleDateString(undefined, {
    day: "numeric",
    month: "short",
    timeZone: "UTC",
  });

const niceTicks = (max: number, target = 3): number[] => {
  if (!(max > 0)) return [0, 1];
  const raw = max / target;
  const power = 10 ** Math.floor(Math.log10(raw));
  const unit = [1, 2, 2.5, 5, 10].find((step) => step * power >= raw) ?? 10;
  const step = Math.max(1, unit * power);
  const ticks: number[] = [];
  for (let value = 0; value < max + step * 0.999; value += step)
    ticks.push(Number(value.toPrecision(12)));
  return ticks;
};

const useDrawn = (): boolean => {
  const [drawn, setDrawn] = useState(false);
  useEffect(() => {
    const reduce = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    const timer = setTimeout(() => setDrawn(true), reduce ? 0 : 30);
    return () => clearTimeout(timer);
  }, []);
  return drawn;
};

type PlotColumn = {
  start: string;
  label: string;
  height: number;
  segments: { id: string; grow: number; color: string; opacity: number }[];
};
type ActivityMarkers = {
  activityDays?: Record<string, number>;
  onActivityDay?: (day: string) => void;
};
function Plot({
  activityDays,
  onActivityDay,
  columns,
  ticks,
  ceiling,
  active,
  label,
  onActiveChange,
}: ActivityMarkers & {
  columns: PlotColumn[];
  ticks: { value: number; label: string }[];
  ceiling: number;
  active: number | null;
  label: string;
  onActiveChange: (index: number | null) => void;
}) {
  const drawn = useDrawn();
  const count = columns.length;
  const stride = Math.max(1, Math.ceil(count / 6));
  const gutter = `calc(${Math.max(...ticks.map((tick) => tick.label.length))}ch + 8px)`;
  const onKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    if (event.key === "ArrowRight" || event.key === "ArrowLeft") {
      event.preventDefault();
      const step = event.key === "ArrowRight" ? 1 : -1;
      const next = (active ?? (step > 0 ? -1 : count)) + step;
      onActiveChange(Math.min(count - 1, Math.max(0, next)));
    } else if (event.key === "Escape") onActiveChange(null);
  };
  return (
    <div
      aria-label={label}
      className={cn(
        "relative rounded-md text-xs leading-none",
        FOCUS_CLASS,
        "focus-visible:ring-offset-4 focus-visible:ring-offset-card"
      )}
      data-slot="spend-breakdown-plot"
      onBlur={() => onActiveChange(null)}
      onKeyDown={onKeyDown}
      onPointerLeave={() => onActiveChange(null)}
      role="group"
      style={{ height: PLOT_HEIGHT + AXIS_HEIGHT }}
      // biome-ignore lint/a11y/noNoninteractiveTabindex: Arrow keys inspect the chart columns.
      tabIndex={0}
    >
      <div aria-hidden="true" className="absolute inset-x-0 top-0" style={{ height: PLOT_HEIGHT }}>
        {ticks.map((tick) => (
          <div
            className="absolute inset-x-0 flex h-0 items-center"
            key={tick.value}
            style={{ bottom: `${(tick.value / ceiling) * 100}%` }}
          >
            <span
              className="flex-none pr-2 text-right text-muted-foreground tabular-nums"
              style={{ width: gutter }}
            >
              {tick.value === 0 ? "" : tick.label}
            </span>
            <span className="h-px min-w-0 flex-1 bg-border/70" />
          </div>
        ))}
      </div>
      <div
        className="absolute top-0 right-0 flex"
        style={{ height: PLOT_HEIGHT + AXIS_HEIGHT, left: gutter }}
      >
        {columns.map((column, index) => (
          <div
            className="relative flex h-full min-w-0 flex-1 justify-center"
            key={column.start}
            onPointerEnter={() => onActiveChange(index)}
          >
            <div className="flex w-full items-end justify-center" style={{ height: PLOT_HEIGHT }}>
              <div
                className={cn(
                  "flex w-[72%] max-w-6 min-w-[3px] origin-bottom flex-col-reverse overflow-hidden motion-reduce:transition-none!",
                  column.height > 0 && "min-h-[2px]",
                  column.height * PLOT_HEIGHT >= 4 && "rounded-t-sm"
                )}
                style={{
                  height: `${column.height * 100}%`,
                  opacity: active === null || active === index ? 1 : 0.4,
                  transform: drawn ? "scaleY(1)" : "scaleY(0)",
                  transition: `transform 500ms ${DRAW_EASE} ${Math.round((index / Math.max(1, count - 1)) * 360)}ms, height 300ms ${DRAW_EASE}, opacity 150ms ease-out`,
                }}
              >
                {column.segments.map((segment) => (
                  <span
                    className="min-h-0 basis-0 transition-[flex-grow,background-color] duration-300 ease-out motion-reduce:transition-none"
                    data-slot="signal-bar-segment"
                    key={segment.id}
                    style={{
                      backgroundColor: segment.color,
                      flexGrow: segment.grow,
                      opacity: segment.opacity,
                    }}
                  />
                ))}
              </div>
            </div>
            {activityDays?.[column.start] && onActivityDay ? (
              <button
                aria-label={`Show investigations for signals on ${column.start} · ${activityDays[column.start]} linked inputs`}
                className="absolute top-0 flex h-5 w-full max-w-6 items-center justify-center rounded-xs focus-visible:ring-2 focus-visible:ring-ring hover:bg-wash-raised"
                onClick={() => onActivityDay(column.start)}
                title={`${column.start} · ${activityDays[column.start]} linked inputs`}
                type="button"
              >
                <span className="size-2 rotate-45 border border-card bg-info" />
              </button>
            ) : null}
            {index % stride === 0 ? (
              <span
                className={cn(
                  "absolute bottom-0 whitespace-nowrap text-muted-foreground",
                  index === 0 && count > 1 && "left-0",
                  index === count - 1 && count > 1 && "right-0",
                  (count === 1 || (index > 0 && index < count - 1)) && "left-1/2 -translate-x-1/2"
                )}
              >
                {column.label}
              </span>
            ) : null}
          </div>
        ))}
      </div>
    </div>
  );
}

export function SignalBreakdown({
  activityDays,
  onActivityDay,
  insights,
  days,
  loading,
  error,
  onRetry,
  selectedType,
  onSelect,
  onDaysChange,
  timePicker,
}: ActivityMarkers & {
  insights: SignalInsight[];
  days: number;
  timePicker?: ReactNode;
  onDaysChange?: (days: 7 | 14 | 30) => void;
  loading: boolean;
  error?: string;
  onRetry: () => void;
  selectedType?: string | null;
  onSelect?: (signalType: string) => void;
}) {
  const [hovered, setHovered] = useState<string | null>(null);
  const [activeColumn, setActiveColumn] = useState<number | null>(null);
  const [expanded, setExpanded] = useState(false);
  const [visibleCount, setVisibleCount] = useState(5);
  const chipAreaRef = useRef<HTMLDivElement>(null);
  const measureRef = useRef<HTMLDivElement>(null);
  const groups = [...insights].sort((a, b) => Number(b.totalCount - a.totalCount));
  const chipMeasureKey = groups
    .map((group) => `${group.signalType}:${group.title}:${group.totalCount}`)
    .join("|");
  useLayoutEffect(() => {
    if (!chipMeasureKey) return;
    const area = chipAreaRef.current;
    const measure = measureRef.current;
    if (!area || !measure) return;
    const update = () => {
      const available = area.clientWidth;
      if (!available) return;
      const widths = Array.from(measure.children, (child) => (child as HTMLElement).offsetWidth);
      const moreWidth = widths.pop() ?? 0;
      let used = 0;
      let count = 0;
      for (const width of widths) {
        const next = used + (count ? 6 : 0) + width;
        const remaining = widths.length - count - 1;
        if (next + (remaining ? moreWidth + 6 : 0) > available) break;
        used = next;
        count++;
      }
      setVisibleCount(Math.max(1, count));
    };
    update();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(update);
    observer.observe(area);
    return () => observer.disconnect();
  }, [chipMeasureKey]);
  const colorSlots = [...insights].sort((a, b) => a.signalType.localeCompare(b.signalType));
  const dates = [
    ...new Set(insights.flatMap((item) => item.dailyCounts.map((day) => day.date))),
  ].sort();
  const valueOn = (group: SignalInsight, date: string) =>
    Number(group.dailyCounts.find((day) => day.date === date)?.count ?? 0n);
  const buckets = dates.map((date) => ({
    date,
    total: groups.reduce((sum, group) => sum + valueOn(group, date), 0),
  }));
  const visible = expanded ? groups : groups.slice(0, visibleCount);
  const focus = visible.find((group) => group.signalType === selectedType);
  const lit = visible.find((group) => group.signalType === hovered) ?? focus;
  const column = activeColumn === null ? undefined : buckets[activeColumn];
  const amountOf = (group: SignalInsight) =>
    column ? valueOn(group, column.date) : Number(group.totalCount);
  const total = groups.reduce((sum, group) => sum + Number(group.totalCount), 0);
  const whole = column ? column.total : total;
  const figure = focus ? amountOf(focus) : whole;
  const peak = Math.max(
    0,
    ...buckets.map((bucket) => (focus ? valueOn(focus, bucket.date) : bucket.total))
  );
  const ceiling = peak || 1;
  const ticks = niceTicks(peak)
    .filter((value) => value <= ceiling)
    .map((value) => ({ label: formatCount(value), value }));
  const hidden = groups.slice(visibleCount);
  const colorOf = (group: SignalInsight) => seriesColor(colorSlots.indexOf(group));
  const columns: PlotColumn[] = buckets.map((bucket) => {
    const parts = (focus ? [focus] : visible).map((group) => ({
      color: colorOf(group),
      id: group.signalType,
      value: valueOn(group, bucket.date),
    }));
    const remainder = bucket.total - parts.reduce((sum, part) => sum + part.value, 0);
    if (!focus && !expanded && hidden.length > 0)
      parts.push({
        color: "var(--muted-foreground)",
        id: "remainder",
        value: Math.max(0, remainder),
      });
    return {
      height: (focus ? valueOn(focus, bucket.date) : bucket.total) / ceiling,
      label: formatDay(bucket.date),
      segments: parts.map((part) => ({
        color: part.color,
        grow: part.value,
        id: part.id,
        opacity: lit && part.id !== lit.signalType ? 0.35 : 1,
      })),
      start: bucket.date,
    };
  });
  const period = dates.length
    ? `${formatDay(dates[0]!)} – ${formatDay(dates.at(-1)!)} UTC`
    : `Last ${days} days`;
  const context = [focus?.title, column ? `${formatDay(column.date)} UTC` : period]
    .filter(Boolean)
    .join(" · ");
  return (
    <section
      aria-busy={loading}
      aria-labelledby="signals-title"
      className="flex min-w-0 flex-col gap-3 p-3"
      data-slot="spend-breakdown"
    >
      <div
        className={cn(ENTER_CLASS, "flex h-6 min-w-0 items-center gap-2")}
        data-slot="spend-breakdown-header"
      >
        <span className="inline-flex size-6 flex-none items-center justify-center rounded-md bg-wash-raised">
          <Icon.chartBar className="size-3.5 text-muted-foreground" />
        </span>
        <h2 className="min-w-0 flex-1 truncate text-sm font-medium" id="signals-title">
          Signals
        </h2>
        {timePicker}
        {!timePicker && onDaysChange && (
          <ButtonGroup aria-label="Signals time range">
            {([7, 14, 30] as const).map((range) => (
              <Button
                aria-label={`Last ${range} days`}
                aria-pressed={days === range}
                key={range}
                onClick={() => onDaysChange(range)}
                size="xs"
                variant={days === range ? "secondary" : "ghost"}
              >
                {range}d
              </Button>
            ))}
          </ButtonGroup>
        )}
      </div>
      {loading ? (
        <Skeleton className="h-80" />
      ) : error ? (
        <div className="grid justify-items-start gap-3 py-8 text-sm" role="alert">
          <p className="text-destructive">{error}</p>
          <Button onClick={onRetry} size="sm" variant="secondary">
            Retry signals
          </Button>
        </div>
      ) : total === 0 ? (
        <p className="px-0.5 py-8 text-center text-sm text-muted-foreground">
          No signals in this period.
        </p>
      ) : (
        <>
          <div
            className={cn(ENTER_CLASS, "flex min-w-0 flex-col gap-1.5 pl-0.5 delay-100")}
            data-slot="spend-breakdown-summary"
          >
            <div className="flex min-w-0 flex-wrap items-baseline gap-x-2 gap-y-1">
              <span className="flex-none text-3xl leading-8 font-medium tracking-tight tabular-nums">
                {formatCount(figure)}
              </span>
              <span className="text-sm text-muted-foreground">signal events</span>
              <span className="min-w-0 text-sm text-muted-foreground">{context}</span>
            </div>
            <output
              aria-live="polite"
              className="sr-only"
            >{`${context}: ${formatCount(figure)} signal events`}</output>
          </div>
          <div className={cn(ENTER_CLASS, "delay-150")}>
            <Plot
              active={column ? activeColumn : null}
              activityDays={activityDays}
              ceiling={ceiling}
              columns={columns}
              label={`Signals by day, ${period}. Use arrow keys to read each day.`}
              onActiveChange={setActiveColumn}
              onActivityDay={onActivityDay}
              ticks={ticks}
            />
          </div>
          <div
            className={cn(ENTER_CLASS, "relative min-w-0 delay-200")}
            data-slot="signal-chip-area"
            ref={chipAreaRef}
          >
            <div
              aria-hidden="true"
              className="pointer-events-none invisible absolute top-0 left-0 flex w-max gap-1.5 whitespace-nowrap"
              ref={measureRef}
            >
              {groups.map((group) => (
                <span className={CHIP_CLASS} key={group.signalType}>
                  <span className="inline-flex min-w-0 items-center gap-2 px-2.5">
                    <span aria-hidden="true" className="size-2 flex-none rounded-xs" />
                    <span className="min-w-0 truncate">{group.title || group.signalType}</span>
                  </span>
                  <span className="inline-flex items-center border-l border-border/70 bg-muted px-2.5 tabular-nums text-muted-foreground">
                    {formatCount(Number(group.totalCount))}
                  </span>
                </span>
              ))}
              <span className={cn(CHIP_CLASS, "items-center px-2")}>+{groups.length}</span>
            </div>
            <ul
              aria-label="Signal breakdown"
              className="m-0 flex list-none flex-wrap gap-1.5 p-0"
              data-slot="spend-breakdown-rows"
            >
              {visible.map((group) => (
                <li key={group.signalType}>
                  <button
                    aria-pressed={focus === group}
                    className={cn(
                      CHIP_CLASS,
                      focus === group && "border-foreground bg-wash-raised"
                    )}
                    data-slot="spend-breakdown-chip"
                    onBlur={() => setHovered(null)}
                    onClick={() => onSelect?.(group.signalType)}
                    onFocus={() => setHovered(group.signalType)}
                    onPointerEnter={() => setHovered(group.signalType)}
                    onPointerLeave={() => setHovered(null)}
                    type="button"
                  >
                    <span className="inline-flex min-w-0 items-center gap-2 px-2.5">
                      <span
                        aria-hidden="true"
                        className="size-2 flex-none rounded-xs"
                        style={{ backgroundColor: colorOf(group) }}
                      />
                      <span className="min-w-0 truncate">{group.title || group.signalType}</span>
                    </span>
                    <span className="inline-flex items-center border-l border-border/70 bg-muted px-2.5 tabular-nums text-muted-foreground">
                      {formatCount(Number(group.totalCount))}
                    </span>
                  </button>
                </li>
              ))}
              {hidden.length > 0 && (
                <li>
                  <button
                    aria-expanded={expanded}
                    aria-label={
                      expanded ? "Show fewer signals" : `Show ${hidden.length} more signals`
                    }
                    className={cn(CHIP_CLASS, "items-center px-2 text-muted-foreground")}
                    onClick={() => {
                      if (
                        expanded &&
                        selectedType &&
                        hidden.some((group) => group.signalType === selectedType)
                      )
                        onSelect?.(selectedType);
                      setHovered(null);
                      setExpanded(!expanded);
                    }}
                    type="button"
                  >
                    {expanded ? "Show less" : `+${hidden.length}`}
                  </button>
                </li>
              )}
            </ul>
          </div>
        </>
      )}
    </section>
  );
}
