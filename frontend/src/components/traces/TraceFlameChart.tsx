import { useMemo } from "react";

import { ModelOptionLabel } from "@/components/model-option-label";
import { Icon } from "@/components/ui/icons";
import type { SpanRow } from "@/hooks/use-traces";
import { formatDuration } from "@/lib/formatters";
import { cn } from "@/lib/utils";
import { traceWindow } from "./lib/tree-building";

const GRID = "grid grid-cols-[minmax(0,1fr)_minmax(3rem,1.65fr)_3.25rem_4rem] items-center gap-2";
const TICKS = [0, 0.25, 0.5, 0.75, 1];
const compact = new Intl.NumberFormat(undefined, { notation: "compact" });

function depthOf(span: SpanRow, byId: Map<string, SpanRow>) {
  let depth = 0;
  const seen = new Set<string>();
  for (let parent = span.parentSpanId; parent && byId.has(parent) && !seen.has(parent); depth++) {
    seen.add(parent);
    parent = byId.get(parent)!.parentSpanId;
  }
  return depth;
}

function tone(span: SpanRow) {
  if (span.statusCode === 2) return "text-destructive";
  if (span.spanType === "llm_call") return "text-cat-1";
  if (span.spanType === "tool_call") return "text-cat-2";
  return "text-cat-4";
}

/** Spans in start order on one time axis, coloured by kind; failures in red. */
export function TraceFlameChart({
  onSpanClick,
  selectedSpanId,
  spans,
}: {
  onSpanClick: (span: SpanRow) => void;
  selectedSpanId: string | null;
  spans: SpanRow[];
}) {
  const timing = useMemo(() => traceWindow(spans), [spans]);
  const rows = useMemo(() => {
    const byId = new Map(spans.map((span) => [span.spanId, span]));
    return [...spans]
      .sort((a, b) => a.startTimeUnixNano - b.startTimeUnixNano)
      .map((span) => ({ depth: depthOf(span, byId), span }));
  }, [spans]);
  if (!timing || !rows.length)
    return <p className="p-3 text-xs text-muted-foreground">No spans to display</p>;
  const { elapsed, start } = timing;
  const at = (ns: number) =>
    elapsed > 0 ? Math.min(100, Math.max(0, ((ns - start) / elapsed) * 100)) : 0;
  const selected = spans.find((span) => span.spanId === selectedSpanId);
  const band = selected && {
    left: at(selected.startTimeUnixNano),
    width: at(selected.startTimeUnixNano + selected.durationNano) - at(selected.startTimeUnixNano),
  };

  return (
    <div aria-label="Trace waterfall" className="min-w-0 text-xs" role="region">
      <div
        className={cn(GRID, "sticky top-0 z-10 h-7 border-b bg-card px-2 text-muted-foreground")}
      >
        <span>Span</span>
        <span className="relative h-full">
          {TICKS.map((tick) => (
            <span
              className={cn(
                "absolute top-1/2 -translate-y-1/2 tabular-nums first:translate-x-0 last:-translate-x-full",
                tick !== 0 && tick !== 1 && "-translate-x-1/2",
                (tick === 0.25 || tick === 0.75) && "hidden lg:inline"
              )}
              key={tick}
              style={{ left: `${tick * 100}%` }}
            >
              {formatDuration((elapsed * tick) / 1e6)}
            </span>
          ))}
        </span>
        <span className="text-right">Tokens</span>
        <span className="text-right">Duration</span>
      </div>
      {rows.map(({ depth, span }) => {
        const left = at(span.startTimeUnixNano);
        const failed = span.statusCode === 2;
        const Glyph =
          span.spanType === "llm_call"
            ? Icon.model
            : span.spanType === "tool_call"
              ? Icon.tool
              : Icon.gitBranch;
        return (
          <button
            aria-pressed={span.spanId === selectedSpanId}
            className={cn(
              GRID,
              "h-7 w-full rounded-sm px-2 text-left outline-none hover:bg-wash-raised focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring aria-pressed:bg-primary/15"
            )}
            key={span.spanId}
            onClick={() => onSpanClick(span)}
            type="button"
          >
            <span
              className="flex min-w-0 items-center gap-1.5"
              style={{ paddingLeft: Math.min(depth, 3) * 8 }}
            >
              {span.model ? (
                <ModelOptionLabel model={span.model} />
              ) : (
                <>
                  <Glyph aria-hidden className={cn("size-3.5 shrink-0", tone(span))} />
                  <span className="truncate">{span.name || span.scopeName || "Unnamed"}</span>
                </>
              )}
              {failed && (
                <Icon.warning aria-label="Failed" className="size-3.5 shrink-0 text-destructive" />
              )}
            </span>
            <span className={cn("relative h-full", tone(span))}>
              {TICKS.map((tick) => (
                <span
                  aria-hidden
                  className="absolute inset-y-0 w-px bg-border/60"
                  key={tick}
                  style={{ left: `${tick * 100}%` }}
                />
              ))}
              {band && (
                <span
                  aria-hidden
                  className="absolute inset-y-0 bg-primary/15"
                  style={{ left: `${band.left}%`, width: `${band.width}%` }}
                />
              )}
              <span
                aria-hidden
                className="absolute top-1/2 h-2 min-w-[3px] -translate-y-1/2 rounded-xs bg-current"
                style={{
                  left: `${left}%`,
                  width: `${at(span.startTimeUnixNano + span.durationNano) - left}%`,
                }}
              />
            </span>
            <span className="text-right tabular-nums text-muted-foreground">
              {span.totalTokens != null ? compact.format(span.totalTokens) : "—"}
            </span>
            <span className="text-right tabular-nums">
              {span.durationNano > 0 ? formatDuration(span.durationNano / 1e6) : "—"}
            </span>
          </button>
        );
      })}
    </div>
  );
}
