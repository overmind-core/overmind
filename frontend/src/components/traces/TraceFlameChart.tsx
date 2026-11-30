import { useMemo } from "react";

import { ModelOptionLabel } from "@/components/model-option-label";
import { Icon } from "@/components/ui/icons";
import type { SpanRow } from "@/hooks/use-traces";
import { formatDuration } from "@/lib/formatters";
import { cn } from "@/lib/utils";
import { buildSpanTree, type SpanTreeNode, traceWindow } from "./lib/tree-building";

const columns =
  "grid grid-cols-[minmax(0,1fr)_minmax(3rem,1.65fr)_3.25rem_4rem] items-center gap-2 px-2";
const compactNumber = new Intl.NumberFormat("en", { notation: "compact" });
const ticks = [0, 0.25, 0.5, 0.75, 1];

function spanColor(span: SpanRow) {
  if (span.statusCode === 2) return "text-destructive";
  if (span.spanType === "llm_call") return "text-cat-1";
  if (span.spanType === "tool_call") return "text-cat-2";
  return "text-cat-4";
}

export function TraceFlameChart({
  spans,
  onSpanClick,
  selectedSpanId,
}: {
  spans: SpanRow[];
  onSpanClick: (span: SpanRow) => void;
  selectedSpanId: string | null;
}) {
  const rows = useMemo(() => {
    const depths = new Map<string, number>();
    function visit(node: SpanTreeNode, depth: number) {
      depths.set(node.id, depth);
      for (const child of node.children) visit(child, depth + 1);
    }
    for (const node of buildSpanTree(spans)) visit(node, 0);
    return [...spans]
      .sort((a, b) => a.startTimeUnixNano - b.startTimeUnixNano)
      .map((span) => ({ depth: Math.min(depths.get(span.spanId) ?? 0, 3), span }));
  }, [spans]);
  const { start, elapsed } = traceWindow(spans);
  const markers = elapsed > 0 ? ticks : [];
  function position(span: SpanRow | undefined) {
    if (
      !span ||
      elapsed <= 0 ||
      !Number.isFinite(span.startTimeUnixNano) ||
      span.startTimeUnixNano < start ||
      !Number.isFinite(span.durationNano) ||
      span.durationNano <= 0
    )
      return;
    return {
      left: `${((span.startTimeUnixNano - start) / elapsed) * 100}%`,
      width: `${(span.durationNano / elapsed) * 100}%`,
    };
  }
  const selectedSpan = spans.find((span) => span.spanId === selectedSpanId);
  const selectedWindow = position(selectedSpan);

  return (
    <div aria-label="Trace waterfall" className="px-1 pb-1 text-xs" role="region">
      <div className={cn(columns, "sticky top-0 z-10 bg-card py-1.5 text-muted-foreground")}>
        <span>Span</span>
        <span className="relative h-4 min-w-0 tabular-nums">
          {markers.map((tick, index) => (
            <span
              className={cn(
                "absolute whitespace-nowrap",
                index % 2 !== 0 && "hidden lg:inline",
                index === 4 ? "-translate-x-full" : index > 0 && "-translate-x-1/2"
              )}
              key={tick}
              style={{ left: `${tick * 100}%` }}
            >
              {tick === 0 ? "0" : formatDuration((elapsed * tick) / 1_000_000)}
            </span>
          ))}
        </span>
        <span className="text-right">Tokens</span>
        <span className="text-right">Duration</span>
      </div>
      {rows.map(({ span, depth }) => {
        const failed = span.statusCode === 2;
        const Glyph =
          span.spanType === "llm_call"
            ? Icon.model
            : span.spanType === "tool_call"
              ? Icon.tool
              : Icon.gitBranch;
        const name = span.name || span.scopeName || "Unnamed span";
        const bar = position(span);
        return (
          <button
            aria-pressed={span.spanId === selectedSpanId}
            className={cn(
              columns,
              "min-h-8 w-full rounded-sm text-left outline-none transition-colors hover:bg-wash-raised focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring aria-pressed:bg-wash-raised"
            )}
            key={span.spanId}
            onClick={() => onSpanClick(span)}
            type="button"
          >
            <span
              className="flex min-w-0 items-center gap-1.5"
              style={{ paddingInlineStart: depth * 8 }}
              title={name}
            >
              {span.model ? (
                <ModelOptionLabel
                  model={span.model}
                  name={span.spanType === "llm_call" ? undefined : name}
                />
              ) : (
                <>
                  <Glyph aria-hidden className={cn("size-3.5 shrink-0", spanColor(span))} />
                  <span className="truncate">{name}</span>
                </>
              )}
              {failed && (
                <Icon.warning aria-label="Failed" className="size-3 shrink-0 text-destructive" />
              )}
            </span>
            <span aria-hidden className="relative h-full min-h-8 min-w-0 overflow-hidden">
              {markers.map((tick) => (
                <span
                  className="absolute inset-y-0 w-px bg-border/70"
                  key={tick}
                  style={{ left: `${tick * 100}%` }}
                />
              ))}
              {selectedWindow && selectedSpan && (
                <span
                  className={cn(
                    "absolute inset-y-0 bg-current opacity-15",
                    spanColor(selectedSpan)
                  )}
                  style={selectedWindow}
                />
              )}
              {bar && (
                <span
                  className={cn(
                    "absolute top-1/2 h-2 min-w-[3px] -translate-y-1/2 rounded-xs bg-current",
                    spanColor(span)
                  )}
                  style={bar}
                />
              )}
            </span>
            <span className="text-right tabular-nums text-muted-foreground">
              {span.totalTokens != null ? compactNumber.format(span.totalTokens) : "—"}
            </span>
            <span className="text-right tabular-nums">
              {span.durationNano > 0 ? formatDuration(span.durationNano / 1_000_000) : "—"}
            </span>
          </button>
        );
      })}
    </div>
  );
}
