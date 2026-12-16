import { useEffect, useState } from "react";

export function ChangeImpact({
  metrics,
  beforeLabel = "Previous",
  afterLabel = "Now",
  spacious = false,
  inline = false,
}: {
  metrics: {
    id: string;
    label: string;
    current: string;
    previous?: string;
    range?: [number, number];
    rangeLabel?: string;
    count?: number;
    tone?: "success" | "error" | "neutral";
  }[];
  beforeLabel?: string;
  afterLabel?: string;
  spacious?: boolean;
  inline?: boolean;
}) {
  const [drawn, setDrawn] = useState(false);
  useEffect(() => {
    const timer = setTimeout(() => setDrawn(true), 220);
    return () => clearTimeout(timer);
  }, []);
  return (
    <div className={spacious ? "space-y-6 py-2" : "space-y-2 pt-2"} data-slot="change-impact">
      <div className="flex justify-end gap-3 text-xs text-muted-foreground">
        <span>○ {beforeLabel}</span>
        <span>● {afterLabel}</span>
      </div>
      <ul className={spacious ? "m-0 list-none space-y-8 p-0" : "m-0 list-none space-y-3 p-0"}>
        {metrics.map((metric) => {
          const before = metric.previous == null ? null : Number.parseFloat(metric.previous);
          const after = Number.parseFloat(metric.current);
          const upper =
            Math.max(Math.abs(before ?? after), Math.abs(after), ...(metric.range ?? []), 0.0001) *
            1.15;
          const position = (v: number) => 8 + Math.max(0, v / upper) * 84;
          const from = position(before ?? after);
          const to = position(after);
          const color =
            metric.tone === "success"
              ? "var(--success)"
              : metric.tone === "error"
                ? "var(--destructive)"
                : "var(--foreground)";
          const measured = Number.isFinite(after);
          return (
            <li
              aria-label={`${metric.label}: ${metric.previous ?? "not measured"} ${beforeLabel.toLowerCase()}, ${metric.current} ${afterLabel.toLowerCase()}${metric.range ? `; ${metric.rangeLabel}: ${metric.range[0]} to ${metric.range[1]}` : ""}${metric.count ? `; ${metric.count} checkpoints` : ""}`}
              className={
                inline
                  ? "grid grid-cols-[minmax(0,1.2fr)_minmax(0,1fr)_auto] items-center gap-2"
                  : "space-y-1.5"
              }
              key={metric.id}
            >
              {inline ? (
                <span className="text-xs leading-4">{metric.label.replace(" · Brier", "")}</span>
              ) : (
                <div
                  className={`flex flex-wrap items-baseline justify-between gap-3 ${spacious ? "text-base" : "text-xs"}`}
                >
                  <span>{metric.label}</span>
                  <span className="shrink-0 tabular-nums">
                    <span className="text-muted-foreground">{metric.previous ?? "—"}</span>
                    <span className="mx-2 text-muted-foreground">→</span>
                    <span style={{ color }}>{metric.current}</span>
                  </span>
                </div>
              )}
              <svg
                aria-hidden="true"
                className={inline ? "h-7 w-full min-w-0" : spacious ? "h-9 w-full" : "h-3 w-full"}
              >
                <line stroke="var(--border)" x1="0" x2="100%" y1="50%" y2="50%" />
                {measured && metric.range && (
                  <line
                    className="transition-all duration-700 ease-out motion-reduce:transition-none"
                    stroke={color}
                    strokeLinecap="round"
                    strokeOpacity="0.2"
                    strokeWidth="12"
                    x1={`${drawn ? position(metric.range[0]) : from}%`}
                    x2={`${drawn ? position(metric.range[1]) : from}%`}
                    y1="50%"
                    y2="50%"
                  />
                )}
                {before != null && (
                  <>
                    <line
                      className="transition-all duration-700 ease-out motion-reduce:transition-none"
                      stroke={color}
                      strokeWidth="1.5"
                      x1={`${from}%`}
                      x2={`${drawn ? to : from}%`}
                      y1="50%"
                      y2="50%"
                    />
                    <circle
                      cx={`${from}%`}
                      cy="50%"
                      fill="var(--card)"
                      r={spacious ? 5 : 3}
                      stroke="var(--muted-foreground)"
                      strokeWidth="1.5"
                    />
                  </>
                )}
                {measured && (
                  <circle
                    className="transition-all duration-700 ease-out motion-reduce:transition-none"
                    cx={`${drawn ? to : from}%`}
                    cy="50%"
                    fill={color}
                    r={spacious ? 6 : 4}
                  />
                )}
              </svg>
              {inline && (
                <span className="text-right text-xs tabular-nums" style={{ color }}>
                  {metric.current}
                </span>
              )}
            </li>
          );
        })}
      </ul>
    </div>
  );
}
