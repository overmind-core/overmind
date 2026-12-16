import { type CSSProperties, useMemo } from "react";

import { ModelOptionLabel } from "@/components/model-option-label";
import { Button } from "@/components/ui/button";
import { EmptyState } from "@/components/ui/empty-state";
import { Icon } from "@/components/ui/icons";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import type { SpanRow } from "@/hooks/use-traces";
import { formatDuration } from "@/lib/formatters";
import { cn } from "@/lib/utils";
import { searchSpanIds, visibleSpanChildren } from "./lib/span-search";
import { buildSpanTree, type SpanTreeNode, traceWindow } from "./lib/tree-building";
import { SpanErrorChip } from "./span-error-chip";
import { SpanTypeChip } from "./span-type-chip";

const columns =
  "grid grid-cols-[minmax(var(--span-label-width),1fr)_minmax(3rem,1.65fr)_3.25rem_4rem] items-center gap-2 px-2";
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
  collapsedNodes,
  onToggleCollapsed,
  search = "",
}: {
  spans: SpanRow[];
  onSpanClick: (span: SpanRow) => void;
  selectedSpanId: string | null;
  collapsedNodes: Set<string>;
  onToggleCollapsed: (id: string) => void;
  search?: string;
}) {
  const rows = useMemo(() => {
    const roots = buildSpanTree(spans);
    const matches = searchSpanIds(roots, search);
    const visible: { depth: number; node: SpanTreeNode }[] = [];
    function visit(node: SpanTreeNode, depth: number) {
      visible.push({ depth, node });
      if (matches || !collapsedNodes.has(node.id)) {
        for (const child of visibleSpanChildren(node.children, matches)) visit(child, depth + 1);
      }
    }
    for (const node of visibleSpanChildren(roots, matches)) visit(node, 0);
    return visible;
  }, [spans, collapsedNodes, search]);
  const labelWidth = 280 + rows.reduce((depth, row) => Math.max(depth, row.depth), 0) * 16;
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

  if (!rows.length && search.trim()) {
    return (
      <EmptyState
        description="Try a span name, type, model or ID."
        icon={Icon.search}
        size="compact"
        title="No matching spans"
      />
    );
  }

  return (
    <div
      aria-label="Trace waterfall"
      className="px-1 pb-1 text-xs"
      role="region"
      style={
        { "--span-label-width": `${labelWidth}px`, minWidth: labelWidth + 360 } as CSSProperties
      }
    >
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
      {rows.map(({ node, depth }) => {
        const { span } = node;
        const expanded = !collapsedNodes.has(node.id);
        const failed = span.statusCode === 2;
        const Glyph =
          span.spanType === "llm_call"
            ? Icon.model
            : span.spanType === "tool_call"
              ? Icon.tool
              : Icon.gitBranch;
        const name = span.name || span.scopeName || "Unnamed span";
        const bar = position(span);
        const recordedType = span.spanType ?? span.spanAttributes["overmind.span.type"];
        return (
          <div className="relative" key={span.spanId}>
            <button
              aria-pressed={span.spanId === selectedSpanId}
              className={cn(
                columns,
                "h-7 w-full rounded-sm text-left outline-none transition-colors focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring",
                failed
                  ? "bg-destructive/10 text-destructive hover:bg-destructive/20 aria-pressed:bg-destructive/20"
                  : "hover:bg-wash-raised aria-pressed:bg-wash-raised"
              )}
              onClick={() => onSpanClick(span)}
              type="button"
            >
              <span
                className="flex min-w-0 items-center gap-1.5"
                style={{ paddingInlineStart: depth * 16 + 24 }}
                title={
                  node.parentSource === "delegation"
                    ? `${name} — grouped by recorded Workshop delegation`
                    : name
                }
              >
                <span className="flex min-w-0 flex-1 items-center gap-1.5 overflow-hidden">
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
                </span>
                <SpanTypeChip type={recordedType} />
                {failed && <SpanErrorChip />}
              </span>
              <span aria-hidden className="relative h-full min-w-0 overflow-hidden">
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
            {node.children.length > 0 && !search.trim() && (
              <Tooltip>
                <TooltipTrigger asChild>
                  <Button
                    aria-expanded={expanded}
                    aria-label={`${expanded ? "Collapse" : "Expand"} ${name}`}
                    className="absolute top-0.5 size-6"
                    onClick={() => onToggleCollapsed(node.id)}
                    size="icon-sm"
                    style={{ left: depth * 16 + 8 }}
                    variant="ghost"
                  >
                    <Icon.chevronRight className={cn("size-3", expanded && "rotate-90")} />
                  </Button>
                </TooltipTrigger>
                <TooltipContent>
                  {expanded ? "Collapse" : "Expand"} {name}
                </TooltipContent>
              </Tooltip>
            )}
          </div>
        );
      })}
    </div>
  );
}
