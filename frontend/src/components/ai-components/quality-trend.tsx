import { useEffect, useId, useRef, useState } from "react";

import { motion, useReducedMotion } from "motion/react";

import { ButtonGroup } from "@/components/ui/button-group";

export function QualityTrend({
  points,
  color,
  format,
  trend,
  hideValue = false,
}: {
  points: { step: number; value: number; trend?: number | null }[];
  color: string;
  format: (value: number) => string;
  trend: string;
  hideValue?: boolean;
}) {
  const id = useId();
  const reduce = useReducedMotion();
  const [picked, setPicked] = useState<number | null>(null);
  const chartRef = useRef<HTMLDivElement>(null);
  const [plotWidth, setPlotWidth] = useState(600);
  const hasPoints = points.length > 0;
  useEffect(() => {
    if (!hasPoints) return;
    const chart = chartRef.current;
    if (!chart || typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(([entry]) => {
      if (entry.contentRect.width > 0) setPlotWidth(entry.contentRect.width);
    });
    observer.observe(chart);
    return () => observer.disconnect();
  }, [hasPoints]);
  if (!hasPoints) return null;
  const first = points[0];
  const last = points.at(-1)!;
  const values = points.flatMap((p) => [p.value, ...(p.trend != null ? [p.trend] : [])]);
  const low = Math.min(...values);
  const high = Math.max(...values);
  const pad = Math.max((high - low) * 0.12, Math.abs(high) * 0.01, 0.0001);
  const x = (step: number) =>
    12 + ((step - first.step) / (last.step - first.step || 1)) * (plotWidth - 24);
  const y = (value: number) => 136 - ((value - low + pad) / (high - low + pad * 2)) * 112;
  const shown = picked == null ? last : points[Math.min(picked, points.length - 1)];
  return (
    <div className="contents" data-slot="quality-trend">
      {(!hideValue || picked != null) && (
        <div className="col-start-2 row-start-1 flex justify-end py-3 pr-4">
          <ButtonGroup
            aria-label="Metric value and whole-run trend"
            className="max-w-full gap-3 border-0 rounded-md px-3 py-2 text-sm font-normal"
            style={{ backgroundColor: `color-mix(in oklab, ${color} 12%, var(--card))`, color }}
          >
            <motion.span
              animate={{ filter: "blur(0px)", opacity: 1 }}
              className="min-w-16 text-center tabular-nums"
              initial={{ filter: reduce ? "none" : "blur(2px)", opacity: reduce ? 1 : 0 }}
              key={format(shown.value)}
              style={{ color }}
              transition={{ duration: reduce ? 0 : 0.12 }}
            >
              {format(shown.value)}
            </motion.span>
            <div className="flex min-w-0 items-center gap-2">
              <span style={{ color }}>{trend.replace(" · whole run", "")}</span>
              {picked != null && (
                <span className="text-muted-foreground">Step {shown.step.toLocaleString()}</span>
              )}
            </div>
          </ButtonGroup>
        </div>
      )}
      <div
        aria-describedby={id}
        aria-label="Metric history"
        aria-valuemax={points.length - 1}
        aria-valuemin={0}
        aria-valuenow={picked ?? points.length - 1}
        aria-valuetext={`Step ${shown.step}: ${format(shown.value)}`}
        className="relative col-span-2 outline-none focus-visible:ring-1 focus-visible:ring-ring"
        onBlur={() => setPicked(null)}
        onKeyDown={(event) => {
          if (!["ArrowLeft", "ArrowRight", "Home", "End", "Escape"].includes(event.key)) return;
          event.preventDefault();
          setPicked(
            event.key === "Escape"
              ? null
              : event.key === "Home"
                ? 0
                : event.key === "End"
                  ? points.length - 1
                  : Math.max(
                      0,
                      Math.min(
                        points.length - 1,
                        (picked ?? points.length - 1) + (event.key === "ArrowLeft" ? -1 : 1)
                      )
                    )
          );
        }}
        onPointerLeave={() => setPicked(null)}
        ref={chartRef}
        role="slider"
        tabIndex={0}
      >
        <span className="sr-only" id={id}>
          Use arrow keys to inspect measurements. Dashed line: whole-run fitted trend.
        </span>
        <svg
          aria-hidden="true"
          className="h-48 w-full"
          preserveAspectRatio="xMidYMid meet"
          viewBox={`0 0 ${plotWidth} 170`}
        >
          {[32, 84, 136].map((at) => (
            <line
              key={at}
              stroke="var(--border)"
              strokeDasharray="2 4"
              x1="12"
              x2={plotWidth - 12}
              y1={at}
              y2={at}
            />
          ))}
          <motion.polyline
            animate={{
              opacity: 1,
              points: points.map((p) => `${x(p.step)},${y(p.value)}`).join(" "),
            }}
            fill="none"
            initial={{ opacity: reduce ? 1 : 0 }}
            stroke={color}
            strokeWidth="1.75"
            transition={{ duration: reduce ? 0 : 0.35 }}
            vectorEffect="non-scaling-stroke"
          />
          {first.trend != null && last.trend != null && (
            <motion.line
              animate={{ opacity: 1 }}
              initial={{ opacity: reduce ? 1 : 0 }}
              stroke="var(--foreground)"
              strokeDasharray="4 5"
              strokeWidth="1"
              transition={{ duration: reduce ? 0 : 0.35 }}
              x1={x(first.step)}
              x2={x(last.step)}
              y1={y(first.trend)}
              y2={y(last.trend)}
            />
          )}
          {picked != null && (
            <line
              stroke="var(--muted-foreground)"
              x1={x(shown.step)}
              x2={x(shown.step)}
              y1="16"
              y2="140"
            />
          )}
          <motion.circle
            animate={{ cx: x(shown.step), cy: y(shown.value), opacity: 1 }}
            fill={color}
            initial={{ opacity: reduce ? 1 : 0 }}
            r="3"
            stroke="var(--card)"
            strokeWidth="1.5"
            transition={{
              cx: { duration: 0 },
              cy: { duration: 0 },
              opacity: { duration: reduce ? 0 : 0.35 },
            }}
          />
          {points.map((point, index) => {
            const start = index ? (x(points[index - 1].step) + x(point.step)) / 2 : 0;
            const end =
              index < points.length - 1
                ? (x(points[index + 1].step) + x(point.step)) / 2
                : plotWidth;
            return (
              <rect
                fill="transparent"
                height="170"
                key={point.step}
                onClick={() => setPicked(index)}
                onPointerEnter={() => setPicked(index)}
                width={Math.max(0, end - start)}
                x={start}
                y="0"
              />
            );
          })}
        </svg>
        <div className="pointer-events-none absolute inset-x-4 bottom-1 flex justify-between text-xs text-muted-foreground">
          <span>Step {first.step.toLocaleString()}</span>
          <span>{last.step.toLocaleString()}</span>
        </div>
      </div>
    </div>
  );
}
