import { useEffect, useId, useMemo, useRef, useState } from "react";

import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import { ListToolbar } from "@/components/ui/list-toolbar";
import { ResizeHandle } from "@/components/ui/resize-handle";
import { SearchInput } from "@/components/ui/search-input";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { useTraceData } from "./contexts/TraceDataContext";
import { useTraceSelection } from "./contexts/TraceSelectionContext";
import { buildSpanTree, collectAllNodeIds } from "./lib/tree-building";
import { SpanTree } from "./SpanTree";
import { TraceFlameChart } from "./TraceFlameChart";

const MIN_HEIGHT = 112;
const MAX_HEIGHT = 640;
const DEFAULT_HEIGHT = 240;
const STICKY_HEADER = 28;

export function TracePanelNavigation() {
  const { spans } = useTraceData();
  const {
    viewMode,
    setViewMode,
    selectedSpanId,
    setSelectedSpanId,
    collapsedNodes,
    expandAll,
    collapseAll,
  } = useTraceSelection();
  const [search, setSearch] = useState("");
  const roots = useMemo(() => buildSpanTree(spans), [spans]);
  const failedSpans = spans.filter((span) => span.statusCode === 2);
  const collapsed = roots.length > 0 && roots.every((root) => collapsedNodes.has(root.id));
  const [height, setHeight] = useState(DEFAULT_HEIGHT);
  const scrollerId = useId();
  const scroller = useRef<HTMLDivElement>(null);
  // Brings the selected row into view inside the bounded scroller, below the sticky axis.
  // biome-ignore lint/correctness/useExhaustiveDependencies: switching view mounts new rows to scroll to
  useEffect(() => {
    const box = scroller.current;
    const row = box?.querySelector<HTMLElement>('button[aria-pressed="true"]');
    if (!box || !row || !selectedSpanId) return;
    const top = row.offsetTop - box.offsetTop;
    if (
      top < box.scrollTop + STICKY_HEADER ||
      top + row.offsetHeight > box.scrollTop + box.clientHeight
    )
      box.scrollTo({ top: top - box.clientHeight / 2 });
  }, [selectedSpanId, viewMode]);
  return (
    <div className="flex min-w-0 flex-col rounded-md border bg-card">
      <div className="flex min-h-10 shrink-0 items-center justify-between gap-2 border-b border-border/70 px-2">
        <Tabs onValueChange={(value) => setViewMode(value as "tree" | "timeline")} value={viewMode}>
          <TabsList aria-label="Span navigation" className="h-7 bg-transparent p-0">
            <TabsTrigger
              className="px-2 text-xs data-[state=active]:bg-muted data-[state=active]:text-foreground data-[state=active]:hover:text-foreground"
              value="tree"
            >
              Tree
            </TabsTrigger>
            <TabsTrigger
              className="px-2 text-xs data-[state=active]:bg-muted data-[state=active]:text-foreground data-[state=active]:hover:text-foreground"
              value="timeline"
            >
              Waterfall
            </TabsTrigger>
          </TabsList>
        </Tabs>
        {viewMode === "tree" && (
          <Tooltip>
            <TooltipTrigger asChild>
              <Button
                aria-label={collapsed ? "Expand all spans" : "Collapse all spans"}
                disabled={!!search.trim()}
                onClick={() => (collapsed ? expandAll() : collapseAll(collectAllNodeIds(roots)))}
                size="icon-sm"
                variant="ghost"
              >
                <Icon.listBox />
              </Button>
            </TooltipTrigger>
            <TooltipContent>{collapsed ? "Expand all spans" : "Collapse all spans"}</TooltipContent>
          </Tooltip>
        )}
      </div>
      {failedSpans.length > 0 && (
        <div className="flex shrink-0 items-center justify-between gap-2 border-b border-border/70 px-3 py-1.5 text-xs">
          <span className="text-muted-foreground">
            {failedSpans.length} failed {failedSpans.length === 1 ? "span" : "spans"}
          </span>
        </div>
      )}
      {viewMode === "tree" && (
        <div className="shrink-0 border-b border-border/70 px-2 py-2">
          <ListToolbar
            search={
              <SearchInput
                aria-keyshortcuts="/"
                className="min-w-0 flex-1"
                label="Search spans"
                onChange={(e) => setSearch(e.target.value)}
                onClear={() => setSearch("")}
                placeholder="Search spans…"
                value={search}
              />
            }
          />
        </div>
      )}
      <div
        className="min-h-0 min-w-0 overflow-auto"
        id={scrollerId}
        ref={scroller}
        style={{ maxHeight: height }}
      >
        {viewMode === "tree" ? (
          <SpanTree search={search} />
        ) : (
          <div className="p-2">
            <TraceFlameChart
              onSpanClick={(span) => setSelectedSpanId(span.spanId)}
              selectedSpanId={selectedSpanId}
              spans={spans}
            />
          </div>
        )}
      </div>
      {viewMode === "timeline" && (
        <ResizeHandle
          axis="y"
          controls={scrollerId}
          label="Resize waterfall"
          max={MAX_HEIGHT}
          min={MIN_HEIGHT}
          onReset={() => setHeight(DEFAULT_HEIGHT)}
          onResize={setHeight}
          step={32}
          value={height}
        />
      )}
    </div>
  );
}
