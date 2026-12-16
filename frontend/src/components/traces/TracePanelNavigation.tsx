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

export function TracePanelNavigation() {
  const { spans } = useTraceData();
  const {
    viewMode,
    setViewMode,
    selectedSpanId,
    setSelectedSpanId,
    collapsedNodes,
    toggleCollapsed,
    expandAll,
    collapseAll,
  } = useTraceSelection();
  const [search, setSearch] = useState("");
  const [height, setHeight] = useState(DEFAULT_HEIGHT);
  const plotId = useId();
  const plot = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!selectedSpanId || viewMode !== "timeline") return;
    const viewport = plot.current;
    const row = viewport?.querySelector('button[aria-pressed="true"]');
    if (!viewport || !row) return;
    const visible = viewport.getBoundingClientRect();
    const bounds = row.getBoundingClientRect();
    if (bounds.top < visible.top + 28 || bounds.bottom > visible.bottom) {
      viewport.scrollTop += bounds.top - visible.top - (visible.height - bounds.height) / 2;
    }
  }, [selectedSpanId, viewMode]);
  const roots = useMemo(() => buildSpanTree(spans), [spans]);
  const failedSpans = spans.filter((span) => span.statusCode === 2);
  const branches = roots.filter((root) => root.children.length > 0);
  const collapsed = branches.length > 0 && branches.every((root) => collapsedNodes.has(root.id));
  return (
    <div className="flex min-w-0 flex-col rounded-md border border-border bg-card">
      <div className="flex min-h-10 shrink-0 items-center justify-between gap-2 px-2">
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
        <Tooltip>
          <TooltipTrigger asChild>
            <Button
              aria-label={collapsed ? "Expand all spans" : "Collapse all spans"}
              disabled={branches.length === 0 || !!search.trim()}
              onClick={() => (collapsed ? expandAll() : collapseAll(collectAllNodeIds(roots)))}
              size="icon-sm"
              variant="ghost"
            >
              <Icon.listBox />
            </Button>
          </TooltipTrigger>
          <TooltipContent>{collapsed ? "Expand all spans" : "Collapse all spans"}</TooltipContent>
        </Tooltip>
      </div>
      {failedSpans.length > 0 && (
        <div className="flex shrink-0 items-center justify-between gap-2 border-b border-border/70 px-3 py-1.5 text-xs">
          <span className="text-muted-foreground">
            {failedSpans.length} failed {failedSpans.length === 1 ? "span" : "spans"}
          </span>
        </div>
      )}
      <div className="shrink-0 border-b border-border/70 px-2 py-2">
        <ListToolbar
          search={
            <SearchInput
              aria-keyshortcuts="/"
              className="min-w-0 flex-1"
              label="Search spans"
              onChange={(e) => setSearch(e.target.value)}
              onClear={() => setSearch("")}
              placeholder="Search spans by name or type…"
              value={search}
            />
          }
        />
      </div>
      <div
        className="min-w-0 overflow-auto overscroll-contain"
        id={plotId}
        ref={plot}
        style={{ maxHeight: height }}
      >
        {viewMode === "tree" ? (
          <SpanTree search={search} />
        ) : (
          <TraceFlameChart
            collapsedNodes={collapsedNodes}
            onSpanClick={(span) => setSelectedSpanId(span.spanId)}
            onToggleCollapsed={toggleCollapsed}
            search={search}
            selectedSpanId={selectedSpanId}
            spans={spans}
          />
        )}
      </div>
      <ResizeHandle
        axis="y"
        controls={plotId}
        getDragSize={() => plot.current?.clientHeight || height}
        label={viewMode === "tree" ? "Resize tree" : "Resize waterfall"}
        max={MAX_HEIGHT}
        min={MIN_HEIGHT}
        onReset={() => setHeight(DEFAULT_HEIGHT)}
        onResize={setHeight}
        step={32}
        value={height}
      />
    </div>
  );
}
