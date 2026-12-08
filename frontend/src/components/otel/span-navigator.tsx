import { useEffect, useMemo, useRef, useState } from "react";

import {
  SpanWaterfall,
  shownRows,
  spanRows,
  spanSwatchClass,
  type WaterfallMarker,
} from "@/components/otel/span-waterfall";
import { Icon } from "@/components/ui/icons";
import { Input } from "@/components/ui/input";
import { Kbd } from "@/components/ui/kbd";
import { formatCost, formatDuration, formatTokens } from "@/lib/otel-rpc/format";
import type { Span } from "@/lib/otel-rpc/gen/v1/trace_pb";
import { attributeNumber } from "@/lib/otel-rpc/genai";
import { cn } from "@/lib/utils";

export function SpanNavigator({
  spans,
  selectedId,
  onSelect,
  markersBySpanId,
  onMarkerSelect,
}: {
  spans: Span[];
  selectedId?: string;
  onSelect: (spanId: string) => void;
  markersBySpanId?: ReadonlyMap<string, WaterfallMarker[]>;
  onMarkerSelect?: (spanId: string) => void;
}) {
  const [mode, setMode] = useState<"tree" | "timeline">("tree");
  const [query, setQuery] = useState("");
  const [collapsed, setCollapsed] = useState<ReadonlySet<string>>(new Set());
  const search = useRef<HTMLInputElement>(null);
  const rows = useMemo(() => spanRows(spans), [spans]);
  const visible = useMemo(() => shownRows(rows, collapsed, query), [rows, collapsed, query]);

  useEffect(() => {
    function onKey(event: KeyboardEvent) {
      if (event.key !== "/" || event.metaKey || event.ctrlKey || event.altKey) return;
      const tag = (event.target as HTMLElement | null)?.tagName;
      if (
        tag === "INPUT" ||
        tag === "TEXTAREA" ||
        (event.target as HTMLElement | null)?.isContentEditable
      )
        return;
      event.preventDefault();
      search.current?.focus();
    }
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  function toggle(spanId: string) {
    setCollapsed((current) => {
      const next = new Set(current);
      if (next.has(spanId)) next.delete(spanId);
      else next.add(spanId);
      return next;
    });
  }

  return (
    <div className="flex h-full min-h-0 flex-col bg-card">
      <div className="flex items-center gap-1 border-b border-border px-2 py-1.5">
        <ModeButton active={mode === "tree"} onClick={() => setMode("tree")}>
          Tree
        </ModeButton>
        <ModeButton active={mode === "timeline"} onClick={() => setMode("timeline")}>
          Timeline
        </ModeButton>
      </div>
      <div className="relative border-b border-border p-2">
        <Input
          aria-label="Search spans"
          className="pr-8"
          onChange={(event) => setQuery(event.target.value)}
          placeholder="Search spans"
          ref={search}
          size="sm"
          value={query}
        />
        <Kbd className="pointer-events-none absolute top-1/2 right-4 -translate-y-1/2 rounded-xs border border-border px-1 font-mono text-xs text-muted-foreground">
          /
        </Kbd>
      </div>
      <div className="min-h-0 flex-1 overflow-hidden">
        {mode === "tree" ? (
          visible.length === 0 ? (
            <p className="px-3 py-4 text-sm text-muted-foreground">No spans match.</p>
          ) : (
            <div className="h-full overflow-y-auto">
              {visible.map((row) => {
                const active = row.span.spanId === selectedId;
                const open = query.trim() ? true : !collapsed.has(row.span.spanId);
                return (
                  <div
                    aria-current={active ? "true" : undefined}
                    className={cn(
                      "flex w-full cursor-pointer items-start gap-1.5 border-b border-border/70 px-2 py-1.5 text-left outline-none focus-visible:ring-2 focus-visible:ring-ring/60",
                      active ? "bg-wash-raised" : "hover:bg-wash-subtle"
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
                    <span aria-hidden className="flex h-5 shrink-0">
                      {Array.from({ length: row.depth }, (_, index) => (
                        <span className="w-3.5 border-l border-border" key={index} />
                      ))}
                    </span>
                    {row.hasChildren ? (
                      <button
                        aria-expanded={open}
                        aria-label={open ? "Collapse children" : "Expand children"}
                        className="mt-0.5 grid size-4 shrink-0 place-items-center rounded-xs text-muted-foreground hover:bg-control hover:text-foreground"
                        onClick={(event) => {
                          event.stopPropagation();
                          toggle(row.span.spanId);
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
                    <span
                      className={cn(
                        "mt-1.5 size-1.5 shrink-0 rounded-xs",
                        spanSwatchClass(row.span)
                      )}
                    />
                    <span className="min-w-0 flex-1">
                      <span className="block truncate text-sm text-foreground">
                        {row.span.name}
                      </span>
                      <span className="block truncate font-mono text-xs text-muted-foreground">
                        {spanMeta(row.span)}
                      </span>
                    </span>
                  </div>
                );
              })}
            </div>
          )
        ) : (
          <SpanWaterfall
            className="h-full"
            collapsed={collapsed}
            compact
            markersBySpanId={markersBySpanId}
            onMarkerSelect={onMarkerSelect}
            onSelect={onSelect}
            onToggleCollapse={toggle}
            query={query}
            selectedId={selectedId}
            spans={spans}
          />
        )}
      </div>
    </div>
  );
}

function ModeButton({
  active,
  onClick,
  children,
}: {
  active: boolean;
  onClick: () => void;
  children: string;
}) {
  return (
    <button
      aria-pressed={active}
      className={cn(
        "rounded-sm px-2 py-1 text-sm transition-colors duration-150",
        active ? "bg-wash-raised text-foreground" : "text-muted-foreground hover:text-foreground"
      )}
      onClick={onClick}
      type="button"
    >
      {children}
    </button>
  );
}

function spanMeta(span: Span): string {
  const tokens = spanTokens(span);
  const cost = spanCost(span);
  const parts = [formatDuration(span.durationNs)];
  if (tokens !== undefined) parts.push(`${formatTokens(BigInt(Math.round(tokens)))} tok`);
  if (cost !== undefined) parts.push(formatCost(cost));
  return parts.join(" · ");
}

function spanTokens(span: Span): number | undefined {
  return (
    attributeNumber(span.attributes, [
      "gen_ai.usage.total_tokens",
      "genai.total_tokens",
      "llm.usage.total_tokens",
    ]) ??
    sum(
      attributeNumber(span.attributes, ["gen_ai.usage.input_tokens", "genai.prompt_tokens"]),
      attributeNumber(span.attributes, ["gen_ai.usage.output_tokens", "genai.completion_tokens"])
    )
  );
}

function spanCost(span: Span): number | undefined {
  return attributeNumber(span.attributes, [
    "overmind.cost",
    "gen_ai.usage.cost",
    "genai.cost",
    "response_cost",
    "cost",
  ]);
}

function sum(left: number | undefined, right: number | undefined): number | undefined {
  if (left === undefined && right === undefined) return undefined;
  return (left ?? 0) + (right ?? 0);
}
