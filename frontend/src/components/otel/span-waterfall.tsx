import { useMemo, useState } from "react";

import type { JsonValue } from "@bufbuild/protobuf";

import { Icon } from "@/components/ui/icons";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import {
  formatDuration,
  formatTime,
  listJson,
  percent,
  spanKind,
  traceBounds,
} from "@/lib/otel-rpc/format";
import type { Span } from "@/lib/otel-rpc/gen/v1/trace_pb";
import { cn } from "@/lib/utils";

export type SpanRow = {
  span: Span;
  depth: number;
  hasChildren: boolean;
  ancestorIds: string[];
};

export type WaterfallMarker = {
  name: string;
  timeNs?: bigint;
};

const TICKS = [0, 25, 50, 75, 100];
const GRID = [25, 50, 75];

const TYPE_BAR: Record<string, string> = {
  agent: "bg-cat-5",
  llm: "bg-cat-4",
  retrieval: "bg-cat-3",
  retriever: "bg-cat-3",
  tool: "bg-cat-2",
  workflow: "bg-cat-1",
};

const TYPE_TEXT: Record<string, string> = {
  agent: "text-cat-5",
  llm: "text-cat-4",
  retrieval: "text-cat-3",
  retriever: "text-cat-3",
  tool: "text-cat-2",
  workflow: "text-cat-1",
};

export function SpanWaterfall({
  spans,
  selectedId,
  onSelect,
  markersBySpanId,
  onMarkerSelect,
  compact = false,
  className,
  query = "",
  collapsed: collapsedIds,
  onToggleCollapse,
}: {
  spans: Span[];
  selectedId?: string;
  onSelect: (spanId: string) => void;
  markersBySpanId?: ReadonlyMap<string, WaterfallMarker[]>;
  onMarkerSelect?: (spanId: string) => void;
  compact?: boolean;
  className?: string;
  query?: string;
  collapsed?: ReadonlySet<string>;
  onToggleCollapse?: (spanId: string) => void;
}) {
  const rows = useMemo(() => spanRows(spans), [spans]);
  const bounds = useMemo(() => traceBounds(spans), [spans]);
  const width = bounds.end - bounds.start;
  const [internalCollapsed, setInternalCollapsed] = useState<ReadonlySet<string>>(new Set());
  const collapsed = collapsedIds ?? internalCollapsed;
  const columns = compact
    ? "grid-cols-[minmax(0,1.05fr)_minmax(0,1fr)]"
    : "grid-cols-[minmax(16rem,1.05fr)_minmax(12rem,1.4fr)]";

  if (rows.length === 0) return null;

  const visible = shownRows(rows, collapsed, query);
  function toggleCollapsed(spanId: string) {
    if (onToggleCollapse) onToggleCollapse(spanId);
    else setInternalCollapsed((current) => toggle(current, spanId));
  }

  return (
    <div className={cn("overflow-y-auto bg-card", className)}>
      <div className={cn("sticky top-0 z-30 grid h-8 border-b border-border bg-card", columns)}>
        <div className="pixel-label flex items-center border-r border-border px-3 text-xs text-muted-foreground">
          Span
        </div>
        <div className="relative">
          {TICKS.map((tick) => (
            <span
              className={cn(
                "absolute top-1/2 font-mono text-xs whitespace-nowrap text-muted-foreground",
                tick === 0
                  ? "left-2 -translate-y-1/2"
                  : tick === 100
                    ? "right-2 -translate-y-1/2"
                    : "-translate-1/2"
              )}
              key={tick}
              style={tick === 0 || tick === 100 ? undefined : { left: `${tick}%` }}
            >
              {axisLabel(width, tick)}
            </span>
          ))}
        </div>
      </div>
      {visible.map((row) => {
        const open = query.trim() ? true : !collapsed.has(row.span.spanId);
        const active = row.span.spanId === selectedId;
        const isError = row.span.statusCode === 2;
        const typeKey = spanTypeKey(row.span);
        const markers = markersFor(row.span, markersBySpanId);
        const offset = percent(row.span.startTimeNs - bounds.start, width);
        const size = Math.max(percent(row.span.durationNs, width), 0.35);
        return (
          <div
            aria-current={active ? "true" : undefined}
            className={cn(
              "relative grid h-9 w-full cursor-pointer items-stretch border-b border-border/70 text-left outline-none last:border-b-0 focus-visible:ring-2 focus-visible:ring-ring/60",
              columns,
              active ? "bg-wash-raised" : "hover:bg-wash-subtle",
              active &&
                "before:absolute before:inset-y-0 before:left-0 before:w-0.5 before:bg-foreground"
            )}
            key={row.span.spanId}
            onClick={() => onSelect(row.span.spanId)}
            onKeyDown={(event) => {
              if (event.key === "Enter" || event.key === " ") {
                event.preventDefault();
                onSelect(row.span.spanId);
              }
            }}
            role="button"
            tabIndex={0}
          >
            <div className="flex min-w-0 items-center gap-1.5 border-r border-border pr-3 pl-1.5">
              <span aria-hidden className="flex h-full shrink-0">
                {Array.from({ length: row.depth }, (_, index) => (
                  <span className="w-3.5 border-l border-border" key={index} />
                ))}
              </span>
              {row.hasChildren ? (
                <button
                  aria-expanded={open}
                  aria-label={open ? "Collapse children" : "Expand children"}
                  className="grid size-4 shrink-0 place-items-center rounded-xs text-muted-foreground hover:bg-control hover:text-foreground"
                  onClick={(event) => {
                    event.stopPropagation();
                    toggleCollapsed(row.span.spanId);
                  }}
                  type="button"
                >
                  <Icon.chevronRight
                    className={cn(
                      "size-3.5 transition-transform duration-150",
                      open && "rotate-90"
                    )}
                  />
                </button>
              ) : (
                <span className="size-4 shrink-0" />
              )}
              {isError ? <span className="size-1.5 shrink-0 rounded-xs bg-destructive" /> : null}
              <span
                className="min-w-0 flex-1 truncate text-sm text-foreground"
                title={row.span.name}
              >
                {row.span.name}
              </span>
              {typeKey !== "span" ? (
                <span className={cn("shrink-0 font-mono text-xs  ", typeText(typeKey, isError))}>
                  {spanTypeLabel(row.span)}
                </span>
              ) : null}
              <span
                className={cn(
                  "w-16 shrink-0 text-right font-mono text-xs tabular-nums",
                  isError ? "text-destructive" : "text-muted-foreground"
                )}
              >
                {formatDuration(row.span.durationNs)}
              </span>
            </div>
            <div className="relative">
              {GRID.map((tick) => (
                <span
                  className="pointer-events-none absolute inset-y-0 w-px bg-border"
                  key={tick}
                  style={{ left: `${tick}%` }}
                />
              ))}
              <Tooltip>
                <TooltipTrigger asChild>
                  <span
                    className={cn(
                      "absolute top-1/2 z-10 h-3.5 -translate-y-1/2 rounded-xs",
                      barClass(typeKey, isError)
                    )}
                    style={{ left: `${offset}%`, minWidth: 3, width: `${size}%` }}
                  />
                </TooltipTrigger>
                <TooltipContent className="grid gap-0.5 font-mono text-xs" side="top">
                  <span>{row.span.name}</span>
                  <span className="text-muted-foreground">
                    {spanTypeLabel(row.span)} · {formatDuration(row.span.durationNs)} · +
                    {formatDuration(row.span.startTimeNs - bounds.start)}
                  </span>
                  <span className="text-muted-foreground">
                    {row.span.serviceName || "unknown service"}
                  </span>
                </TooltipContent>
              </Tooltip>
              {markers.map((marker, index) => {
                const at = marker.timeNs ?? row.span.startTimeNs;
                const pos = clampPercent(percent(at - bounds.start, width));
                const failed = markerIsError(marker.name);
                return (
                  <Tooltip key={`${row.span.spanId}-marker-${index}`}>
                    <TooltipTrigger asChild>
                      <span
                        className={cn(
                          "absolute top-1/2 z-20 size-2 -translate-x-1/2 -translate-y-1/2 rotate-45 border border-background",
                          failed ? "bg-destructive" : "bg-warning"
                        )}
                        onClick={(event) => {
                          event.stopPropagation();
                          onSelect(row.span.spanId);
                          onMarkerSelect?.(row.span.spanId);
                        }}
                        onKeyDown={(event) => {
                          if (event.key !== "Enter" && event.key !== " ") return;
                          event.preventDefault();
                          event.stopPropagation();
                          onSelect(row.span.spanId);
                          onMarkerSelect?.(row.span.spanId);
                        }}
                        role="button"
                        style={{ left: `${pos}%` }}
                        tabIndex={0}
                      />
                    </TooltipTrigger>
                    <TooltipContent className="font-mono text-xs" side="top">
                      <span>{marker.name}</span>
                      {marker.timeNs ? (
                        <span className="ml-2 opacity-75">{formatTime(marker.timeNs)}</span>
                      ) : null}
                    </TooltipContent>
                  </Tooltip>
                );
              })}
            </div>
          </div>
        );
      })}
    </div>
  );
}

export function orderedSpans(spans: Span[]): Span[] {
  return spanRows(spans).map((row) => row.span);
}

export function spanTypeLabel(span: Span): string {
  const key = spanTypeKey(span);
  if (key === "llm") return "LLM";
  if (key === "span") {
    const kind = spanKind(span.kind);
    return kind.charAt(0).toUpperCase() + kind.slice(1);
  }
  return key.charAt(0).toUpperCase() + key.slice(1);
}

export function spanSwatchClass(span: Span): string {
  return barClass(spanTypeKey(span), span.statusCode === 2);
}

export function shownRows(
  rows: SpanRow[],
  collapsed: ReadonlySet<string>,
  query: string
): SpanRow[] {
  const needle = query.trim().toLowerCase();
  if (!needle) return rows.filter((row) => row.ancestorIds.every((id) => !collapsed.has(id)));
  const matched = new Set(
    rows.filter((row) => row.span.name.toLowerCase().includes(needle)).map((row) => row.span.spanId)
  );
  const shown = new Set<string>();
  for (const row of rows) {
    if (!matched.has(row.span.spanId)) continue;
    shown.add(row.span.spanId);
    for (const id of row.ancestorIds) shown.add(id);
  }
  return rows.filter((row) => shown.has(row.span.spanId));
}

export function spanRows(spans: Span[]): SpanRow[] {
  const nodes = new Map(spans.map((span) => [span.spanId, { children: [] as Span[], span }]));
  const roots: Span[] = [];
  for (const span of spans) {
    const parent = span.parentSpanId ? nodes.get(span.parentSpanId) : undefined;
    if (parent && span.parentSpanId !== span.spanId) parent.children.push(span);
    else roots.push(span);
  }
  const byStart = (left: Span, right: Span) =>
    left.startTimeNs < right.startTimeNs ? -1 : left.startTimeNs > right.startTimeNs ? 1 : 0;
  const ordered: SpanRow[] = [];
  const visit = (span: Span, depth: number, ancestorIds: string[]) => {
    const children = nodes.get(span.spanId)?.children ?? [];
    children.sort(byStart);
    ordered.push({ ancestorIds, depth, hasChildren: children.length > 0, span });
    for (const child of children) visit(child, depth + 1, [...ancestorIds, span.spanId]);
  };
  roots.sort(byStart);
  for (const root of roots) visit(root, 0, []);
  return ordered;
}

function spanTypeKey(span: Span): string {
  const explicit = span.attributes?.["overmind.span.type"];
  if (typeof explicit === "string" && explicit) return explicit.toLowerCase();
  const operation = span.attributes?.["gen_ai.operation.name"];
  if (typeof operation === "string" && operation) return operationKey(operation);
  return operationKey(span.name);
}

function operationKey(value: string): string {
  const key = value.toLowerCase();
  if (key.includes("tool")) return "tool";
  if (key.includes("embed") || key.includes("retriev")) return "retrieval";
  if (key.includes("agent")) return "agent";
  if (key.includes("workflow")) return "workflow";
  if (
    key.includes("llm") ||
    key.includes("chat") ||
    key.includes("generat") ||
    key.includes("complet")
  )
    return "llm";
  return "span";
}

function barClass(typeKey: string, isError: boolean): string {
  if (isError) return "bg-destructive";
  return TYPE_BAR[typeKey] ?? "bg-cat-6";
}

function typeText(typeKey: string, isError: boolean): string {
  if (isError) return "text-destructive";
  return TYPE_TEXT[typeKey] ?? "text-muted-foreground";
}

function markersFor(
  span: Span,
  markersBySpanId: ReadonlyMap<string, WaterfallMarker[]> | undefined
): WaterfallMarker[] {
  const provided = markersBySpanId?.get(span.spanId);
  if (provided) return provided;
  return listJson(span.events).flatMap((item): WaterfallMarker[] => {
    if (!item || typeof item !== "object" || Array.isArray(item)) return [];
    const record = item as Record<string, JsonValue>;
    const name = typeof record.name === "string" && record.name ? record.name : "event";
    const rawTime = record.time_unix_nano;
    let timeNs: bigint | undefined;
    if (typeof rawTime === "number" && Number.isFinite(rawTime) && rawTime > 0)
      timeNs = BigInt(Math.trunc(rawTime));
    else if (typeof rawTime === "string" && /^\d+$/.test(rawTime) && rawTime !== "0")
      timeNs = BigInt(rawTime);
    return [{ name, timeNs }];
  });
}

function markerIsError(name: string): boolean {
  const lower = name.toLowerCase();
  return lower.includes("exception") || lower.includes("error") || lower.includes("fail");
}

function axisLabel(width: bigint, tick: number): string {
  if (tick <= 0 || width <= 0n) return "0";
  return formatDuration(scale(width, tick));
}

function scale(whole: bigint, tick: number): bigint {
  if (tick >= 100) return whole;
  return (whole * BigInt(tick)) / 100n;
}

function clampPercent(value: number): number {
  if (!Number.isFinite(value)) return 0;
  return Math.min(100, Math.max(0, value));
}

function toggle(current: ReadonlySet<string>, id: string): ReadonlySet<string> {
  const next = new Set(current);
  if (next.has(id)) next.delete(id);
  else next.add(id);
  return next;
}
