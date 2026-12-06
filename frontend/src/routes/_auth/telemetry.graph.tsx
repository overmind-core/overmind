import { useCallback, useEffect, useMemo, useState } from "react";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { createFileRoute, redirect, stripSearchParams } from "@tanstack/react-router";

import { ExecutionGraphCanvas } from "@/components/otel/graph/execution-graph-canvas";
import {
  type EdgeFilterMode,
  filterEdgesByMode,
  formatCompactCount,
  formatDurationMs,
  formatPercent,
  formatScore,
  stripNodePrefix,
} from "@/components/otel/graph/graph-layout";
import { PathInspector } from "@/components/otel/graph/path-inspector";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import { Input } from "@/components/ui/input";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Skeleton } from "@/components/ui/skeleton";
import { featureFlags } from "@/lib/feature-flags";
import { graphClient } from "@/lib/otel-rpc/connect";
import { errorMessage } from "@/lib/otel-rpc/error";
import type { CodebaseContext, GraphPath } from "@/lib/otel-rpc/gen/v1/graph_pb";
import { type GraphSearch, parseGraphSearch } from "@/lib/otel-rpc/page-search";
import { graphQuery, listPathsQuery, servicesQuery } from "@/lib/otel-rpc/queries";

export const Route = createFileRoute("/_auth/telemetry/graph")({
  beforeLoad: ({ search }) => {
    if (!featureFlags.graph)
      throw redirect({
        replace: true,
        search: { projectId: search.projectId },
        to: "/telemetry/reporting",
      });
  },
  component: GraphPage,
  search: {
    middlewares: [stripSearchParams({ edges: "all", panel: "paths" })],
  },
  validateSearch: parseGraphSearch,
});

type LeftTab = "paths" | "context";

const EDGE_FILTER_OPTIONS: { value: EdgeFilterMode; label: string }[] = [
  { label: "All edges", value: "all" },
  { label: "Flow + Loops", value: "flow" },
  { label: "Hierarchy", value: "hierarchy" },
];

function GraphPage() {
  const search = Route.useSearch();
  const navigate = Route.useNavigate();
  const queryClient = useQueryClient();
  const service = search.service ?? "";
  const edgeFilter: EdgeFilterMode = search.edges ?? "all";
  const leftTab: LeftTab = search.panel ?? "paths";
  const selectedPathId = search.path ?? null;
  const filterNodeId = search.node ?? null;
  const [searchQuery, setSearchQuery] = useState(search.q ?? "");
  const [fitViewTrigger, setFitViewTrigger] = useState(0);
  const [amendFeedback, setAmendFeedback] = useState<string | null>(null);

  const update = useCallback(
    (patch: Partial<GraphSearch>) => {
      void navigate({
        replace: true,
        resetScroll: false,
        search: (prev) => ({ ...prev, ...patch }),
      });
    },
    [navigate]
  );

  useEffect(() => {
    setSearchQuery(search.q ?? "");
  }, [search.q]);

  useEffect(() => {
    const handle = window.setTimeout(() => {
      const next = searchQuery.trim();
      if (next === (search.q ?? "")) return;
      update({ q: next || undefined });
    }, 250);
    return () => window.clearTimeout(handle);
  }, [search.q, searchQuery, update]);

  const allServicesQuery = useQuery(servicesQuery());
  const graphRes = useQuery(graphQuery(service || undefined, 200));
  const filteredPathsRes = useQuery({
    ...listPathsQuery(service || undefined, filterNodeId || undefined, 200),
    enabled: filterNodeId !== null,
  });

  const amendMutation = useMutation({
    mutationFn: () => graphClient.rebuildGraph({}),
    onSuccess: async (report) => {
      const amended = Number(report.amendedTraces);
      setAmendFeedback(
        amended > 0
          ? `+${amended} amended (rev #${report.revision})`
          : `Up to date (rev #${report.revision})`
      );
      await queryClient.invalidateQueries({ queryKey: ["graph"] });
      window.setTimeout(() => setAmendFeedback(null), 3500);
    },
  });

  const graph = graphRes.data;
  const nodes = useMemo(() => graph?.nodes ?? [], [graph]);
  const allEdges = useMemo(() => graph?.edges ?? [], [graph]);
  const visibleEdges = useMemo(
    () => filterEdgesByMode(allEdges, edgeFilter),
    [allEdges, edgeFilter]
  );
  const context = graph?.context;

  // Combine services discovered in graph context + trace service list so the dropdown stays complete.
  const serviceOptions = useMemo(() => {
    const set = new Set<string>();
    for (const svc of allServicesQuery.data?.serviceNames ?? []) set.add(svc);
    for (const svc of context?.services ?? []) set.add(svc);
    return Array.from(set).sort((a, b) => a.localeCompare(b));
  }, [allServicesQuery.data?.serviceNames, context?.services]);

  const basePaths: GraphPath[] = useMemo(() => {
    if (filterNodeId && filteredPathsRes.data) {
      return filteredPathsRes.data.paths;
    }
    const paths = graph?.paths ?? [];
    if (filterNodeId) {
      return paths.filter((p) => p.nodeIds.includes(filterNodeId));
    }
    return paths;
  }, [filterNodeId, filteredPathsRes.data, graph]);

  const visiblePaths = useMemo(() => {
    const q = searchQuery.trim().toLowerCase();
    if (!q) return basePaths;
    return basePaths.filter(
      (p) =>
        p.signature.toLowerCase().includes(q) ||
        p.collapsedSignature.toLowerCase().includes(q) ||
        p.services.some((s) => s.toLowerCase().includes(q)) ||
        p.nodeIds.some((n) => n.toLowerCase().includes(q))
    );
  }, [basePaths, searchQuery]);

  const selectedPath = useMemo(() => {
    if (!selectedPathId) return null;
    return (
      basePaths.find((p) => p.pathId === selectedPathId) ??
      graph?.paths.find((p) => p.pathId === selectedPathId) ??
      null
    );
  }, [selectedPathId, basePaths, graph]);

  const nodeLabelMap = useMemo(() => {
    const map = new Map<string, string>();
    for (const n of nodes) map.set(n.nodeId, n.label);
    return map;
  }, [nodes]);

  const totalTraces = Number(context?.totalTraces ?? 0n);

  function handleServiceChange(value: string) {
    const nextService = value === "__all__" ? "" : value;
    update({
      node: undefined,
      path: undefined,
      service: nextService || undefined,
    });
  }

  function handleNodeClick(nodeId: string) {
    update({
      node: filterNodeId === nodeId ? undefined : nodeId,
      panel: undefined,
    });
  }

  function handleClearSelection() {
    update({ node: undefined, path: undefined });
  }

  return (
    <main className="obs-metrics flex h-[calc(100svh-3.5rem)] flex-col overflow-hidden bg-background">
      {/* Top Toolbar */}
      <div className="flex shrink-0 flex-wrap items-center justify-between gap-2 border-b border-border bg-card px-3.5 py-2">
        <div className="flex flex-wrap items-center gap-2">
          <Select onValueChange={handleServiceChange} value={service || "__all__"}>
            <SelectTrigger className="w-[210px] border-border bg-background font-mono text-xs">
              <SelectValue placeholder="All services" />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value="__all__">All services</SelectItem>
              {serviceOptions.map((svc) => (
                <SelectItem className="font-mono text-xs" key={svc} value={svc}>
                  {svc}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>

          {/* Edge filter toggle */}
          <div className="inline-flex h-8 items-center rounded-sm border border-border bg-background p-0.5">
            {EDGE_FILTER_OPTIONS.map((opt) => (
              <button
                className={[
                  "h-full rounded-sm px-2.5 text-xs transition-colors",
                  edgeFilter === opt.value
                    ? "bg-primary font-medium text-primary-foreground"
                    : "text-muted-foreground hover:text-foreground",
                ].join(" ")}
                key={opt.value}
                onClick={() => update({ edges: opt.value === "all" ? undefined : opt.value })}
                type="button"
              >
                {opt.label}
              </button>
            ))}
          </div>

          {/* Live graph metadata badge */}
          {context && (
            <div className="hidden items-center gap-1.5 rounded-sm border border-border bg-background px-2.5 py-1 font-mono text-xs text-muted-foreground lg:inline-flex">
              <span className="text-foreground">rev #{context.revision.toString()}</span>
              <span>·</span>
              <span>{nodes.length} nodes</span>
              <span>·</span>
              <span>{visibleEdges.length} edges</span>
              <span>·</span>
              <span>{formatCompactCount(context.totalPaths)} paths</span>
              <span>·</span>
              <span>{formatCompactCount(context.totalTraces)} traces</span>
            </div>
          )}
        </div>

        <div className="flex items-center gap-1.5">
          {amendFeedback && (
            <span className="rounded-sm border border-success/40 bg-success/10 px-2 py-1 font-mono text-xs text-success">
              {amendFeedback}
            </span>
          )}
          {(selectedPathId || filterNodeId) && (
            <Button onClick={handleClearSelection} size="sm" variant="outline">
              <Icon.close className="size-3.5" />
              Clear path
            </Button>
          )}
          <Button
            disabled={nodes.length === 0}
            onClick={() => setFitViewTrigger((n) => n + 1)}
            size="sm"
            variant="secondary"
          >
            <Icon.fullscreen className="size-3.5" />
            Fit view
          </Button>
          <Button
            disabled={amendMutation.isPending}
            onClick={() => amendMutation.mutate()}
            size="sm"
            variant="default"
          >
            <Icon.circle className={amendMutation.isPending ? "size-3.5 " : "size-3.5"} />
            Amend graph
          </Button>
        </div>
      </div>

      {/* Three-Pane Interactive Workspace */}
      <div className="flex min-h-0 flex-1 overflow-hidden">
        {/* Left Rail: Paths | Codebase Context */}
        <aside className="flex h-full w-[316px] shrink-0 flex-col border-r border-border bg-card">
          <div className="grid grid-cols-2 border-b border-border p-1.5">
            <button
              className={[
                "inline-flex h-7 items-center justify-center gap-1.5 rounded-sm text-xs font-medium transition-colors",
                leftTab === "paths"
                  ? "bg-primary text-primary-foreground"
                  : "text-muted-foreground hover:text-foreground",
              ].join(" ")}
              onClick={() => update({ panel: undefined })}
              type="button"
            >
              <Icon.circle className="size-3.5" />
              Paths ({visiblePaths.length})
            </button>
            <button
              className={[
                "inline-flex h-7 items-center justify-center gap-1.5 rounded-sm text-xs font-medium transition-colors",
                leftTab === "context"
                  ? "bg-primary text-primary-foreground"
                  : "text-muted-foreground hover:text-foreground",
              ].join(" ")}
              onClick={() => update({ panel: "context" })}
              type="button"
            >
              <Icon.circle className="size-3.5" />
              Codebase Context
            </button>
          </div>

          {leftTab === "paths" ? (
            <div className="flex min-h-0 flex-1 flex-col">
              <div className="space-y-2 border-b border-border p-2.5">
                <div className="relative">
                  <Icon.circle className="pointer-events-none absolute top-1/2 left-2.5 size-3.5 -translate-y-1/2 text-muted-foreground" />
                  <Input
                    className="border-border bg-background pl-8 font-mono text-xs"
                    onChange={(e) => setSearchQuery(e.target.value)}
                    placeholder="Filter paths by node or signature…"
                    value={searchQuery}
                  />
                </div>
                {filterNodeId && (
                  <div className="flex items-center justify-between gap-2 rounded-sm border border-warning/50 bg-warning/10 px-2 py-1 text-xs text-warning">
                    <span className="truncate font-mono">
                      Node: {nodeLabelMap.get(filterNodeId) ?? stripNodePrefix(filterNodeId)}
                    </span>
                    <button
                      aria-label="Clear node filter"
                      className="shrink-0 hover:text-foreground"
                      onClick={() => update({ node: undefined })}
                      type="button"
                    >
                      <Icon.close className="size-3" />
                    </button>
                  </div>
                )}
              </div>

              <div className="min-h-0 flex-1 overflow-y-auto p-2">
                {graphRes.isPending ? (
                  <div className="space-y-2 p-1">
                    <Skeleton className="h-20 w-full" />
                    <Skeleton className="h-20 w-full" />
                    <Skeleton className="h-20 w-full" />
                  </div>
                ) : visiblePaths.length === 0 ? (
                  <div className="rounded-sm border border-dashed border-border bg-background/50 p-6 text-center text-xs text-muted-foreground">
                    {nodes.length === 0
                      ? "No traces in execution graph yet. Click Amend graph."
                      : "No paths match the current filter."}
                  </div>
                ) : (
                  <div className="space-y-1.5">
                    {visiblePaths.map((path) => {
                      const isSelected = selectedPathId === path.pathId;
                      const share = totalTraces > 0 ? Number(path.traceCount) / totalTraces : 0;
                      return (
                        <button
                          className={[
                            "w-full rounded-sm border p-2.5 text-left transition-colors",
                            isSelected
                              ? "border-primary bg-wash-raised"
                              : "border-border bg-background hover:border-foreground/50 hover:bg-wash-subtle",
                          ].join(" ")}
                          key={path.pathId}
                          onClick={() =>
                            update({
                              path: selectedPathId === path.pathId ? undefined : path.pathId,
                            })
                          }
                          type="button"
                        >
                          {/* Compact arrow preview */}
                          <div className="flex items-start justify-between gap-1.5">
                            <p
                              className="line-clamp-2 font-mono text-xs leading-snug text-foreground"
                              title={path.collapsedSignature}
                            >
                              {path.collapsedSignature.replaceAll(" -> ", " → ")}
                            </p>
                            {path.hasLoops && (
                              <span
                                className="inline-flex shrink-0 items-center gap-0.5 rounded-sm border border-warning/40 bg-warning/10 px-1 py-0.5 font-mono text-xs leading-none text-warning"
                                title={`${path.loopCount} loop transitions`}
                              >
                                ↻ {path.loopCount}
                              </span>
                            )}
                          </div>

                          {/* Share bar */}
                          <div className="mt-2 flex items-center gap-2">
                            <div className="h-1 flex-1 overflow-hidden rounded-sm bg-card">
                              <div
                                className={isSelected ? "h-full bg-primary" : "h-full bg-info/80"}
                                style={{ width: `${Math.min(100, Math.max(3, share * 100))}%` }}
                              />
                            </div>
                            <span className="shrink-0 font-mono text-xs text-foreground">
                              {formatCompactCount(path.traceCount)} ({formatPercent(share)})
                            </span>
                          </div>

                          {/* Stats row */}
                          <div className="mt-1.5 flex flex-wrap items-center justify-between gap-1 font-mono text-xs text-muted-foreground">
                            <div className="flex items-center gap-1.5">
                              <span>{formatDurationMs(path.avgDurationMs)}</span>
                              {path.totalTokens > 0n && (
                                <>
                                  <span>·</span>
                                  <span>{formatCompactCount(path.totalTokens)} tok</span>
                                </>
                              )}
                              {path.avgEvalScore !== undefined && (
                                <>
                                  <span>·</span>
                                  <span className="text-success">
                                    eval {formatScore(path.avgEvalScore)}
                                  </span>
                                </>
                              )}
                            </div>
                            {path.errorCount > 0n && (
                              <span className="inline-flex items-center gap-0.5 text-destructive">
                                <Icon.warning className="size-2.5" />
                                {formatCompactCount(path.errorCount)}
                              </span>
                            )}
                          </div>
                        </button>
                      );
                    })}
                  </div>
                )}
              </div>
            </div>
          ) : (
            <CodebaseContextRail
              activeNodeId={filterNodeId}
              activeService={service}
              context={context}
              nodeLabelMap={nodeLabelMap}
              onSelectNode={(nodeId) => {
                update({ node: nodeId, panel: undefined });
              }}
              onSelectService={(svc) => handleServiceChange(svc === service ? "__all__" : svc)}
            />
          )}
        </aside>

        {/* Center Canvas */}
        <section className="relative min-w-0 flex-1 bg-background">
          {graphRes.isError ? (
            <div className="flex h-full items-center justify-center p-6">
              <div className="max-w-md rounded-sm border border-destructive/40 bg-card p-4 text-xs text-destructive">
                Failed to load execution graph: {errorMessage(graphRes.error)}
              </div>
            </div>
          ) : graphRes.isPending ? (
            <div className="flex h-full items-center justify-center">
              <div className="space-y-2 text-center">
                <Icon.circle className="mx-auto size-5  text-muted-foreground" />
                <p className="text-xs text-muted-foreground">Loading execution graph…</p>
              </div>
            </div>
          ) : nodes.length === 0 ? (
            <div className="flex h-full items-center justify-center p-6">
              <div className="max-w-sm rounded-sm border border-border bg-card p-5 text-center">
                <Icon.circle className="mx-auto mb-2 size-6 text-muted-foreground" />
                <h2 className="text-sm font-medium text-foreground">No execution graph nodes</h2>
                <p className="mt-1 text-xs text-muted-foreground">
                  Ingest traces or run an amendment pass to build the unified execution graph.
                </p>
                <Button
                  className="mt-3"
                  disabled={amendMutation.isPending}
                  onClick={() => amendMutation.mutate()}
                  size="sm"
                >
                  <Icon.circle className="size-3.5" />
                  Amend graph now
                </Button>
              </div>
            </div>
          ) : (
            <ExecutionGraphCanvas
              edges={visibleEdges}
              filterNodeId={filterNodeId}
              fitViewTrigger={fitViewTrigger}
              nodes={nodes}
              onNodeClick={handleNodeClick}
              selectedPath={selectedPath}
            />
          )}
        </section>

        {/* Right Inspector Panel (visible when a path is selected) */}
        {selectedPathId && (
          <PathInspector onClose={() => update({ path: undefined })} pathId={selectedPathId} />
        )}
      </div>
    </main>
  );
}

function CodebaseContextRail({
  context,
  nodeLabelMap,
  activeService,
  activeNodeId,
  onSelectService,
  onSelectNode,
}: {
  context: CodebaseContext | undefined;
  nodeLabelMap: Map<string, string>;
  activeService: string;
  activeNodeId: string | null;
  onSelectService: (service: string) => void;
  onSelectNode: (nodeId: string) => void;
}) {
  if (!context) {
    return <div className="p-4 text-xs text-muted-foreground">No codebase context loaded yet.</div>;
  }

  return (
    <div className="min-h-0 flex-1 space-y-4 overflow-y-auto p-3">
      {/* Totals summary */}
      <div className="grid grid-cols-3 gap-1.5">
        <div className="rounded-sm border border-border bg-background p-2">
          <div className="text-xs text-muted-foreground">Traces</div>
          <div className="font-mono text-xs font-semibold text-foreground">
            {formatCompactCount(context.totalTraces)}
          </div>
        </div>
        <div className="rounded-sm border border-border bg-background p-2">
          <div className="text-xs text-muted-foreground">Spans</div>
          <div className="font-mono text-xs font-semibold text-foreground">
            {formatCompactCount(context.totalSpans)}
          </div>
        </div>
        <div className="rounded-sm border border-border bg-background p-2">
          <div className="text-xs text-muted-foreground">Paths</div>
          <div className="font-mono text-xs font-semibold text-foreground">
            {formatCompactCount(context.totalPaths)}
          </div>
        </div>
      </div>

      {/* Services */}
      <ContextSection count={context.services.length} title="Services">
        <div className="flex flex-wrap gap-1">
          {context.services.map((svc) => (
            <button
              className={[
                "rounded-sm border px-2 py-0.5 font-mono text-xs transition-colors",
                activeService === svc
                  ? "border-primary bg-primary text-primary-foreground"
                  : "border-border bg-background text-foreground hover:border-foreground/50",
              ].join(" ")}
              key={svc}
              onClick={() => onSelectService(svc)}
              type="button"
            >
              {svc}
            </button>
          ))}
        </div>
      </ContextSection>

      {/* Entrypoints */}
      <NodeRefSection
        accentClass="border-info/40 bg-info/10 text-info"
        activeNodeId={activeNodeId}
        nodeIds={context.entrypoints}
        nodeLabelMap={nodeLabelMap}
        onSelectNode={onSelectNode}
        title="Entrypoints"
      />

      {/* Exits / Outputs */}
      <NodeRefSection
        accentClass="border-border bg-border text-muted-foreground"
        activeNodeId={activeNodeId}
        nodeIds={context.exits}
        nodeLabelMap={nodeLabelMap}
        onSelectNode={onSelectNode}
        title="Exits / Outputs"
      />

      {/* Loop Nodes */}
      <NodeRefSection
        accentClass="border-warning/40 bg-warning/10 text-warning"
        activeNodeId={activeNodeId}
        nodeIds={context.loopNodes}
        nodeLabelMap={nodeLabelMap}
        onSelectNode={onSelectNode}
        prefix="↻ "
        title="Loop Nodes"
      />

      {/* Models */}
      {context.models.length > 0 && (
        <ContextSection count={context.models.length} title="Models">
          <div className="space-y-1">
            {context.models.map((model) => (
              <div
                className="flex items-center gap-1.5 truncate rounded-sm border border-border bg-background px-2 py-1 font-mono text-xs text-foreground"
                key={model}
                title={model}
              >
                <Icon.circle className="size-3 shrink-0 text-info" />
                <span className="truncate">{model}</span>
              </div>
            ))}
          </div>
        </ContextSection>
      )}

      {/* Tools */}
      {context.tools.length > 0 && (
        <ContextSection count={context.tools.length} title="Tools">
          <div className="flex flex-wrap gap-1">
            {context.tools.map((tool) => {
              const candidateNodeId = `tool:${tool}`;
              const clickable = nodeLabelMap.has(candidateNodeId);
              if (clickable) {
                return (
                  <button
                    className={[
                      "inline-flex items-center gap-1 rounded-sm border px-1.5 py-0.5 font-mono text-xs transition-colors",
                      activeNodeId === candidateNodeId
                        ? "border-primary bg-primary text-primary-foreground"
                        : "border-border bg-border text-muted-foreground hover:border-border",
                    ].join(" ")}
                    key={tool}
                    onClick={() => onSelectNode(candidateNodeId)}
                    type="button"
                  >
                    <Icon.settings className="size-2.5 shrink-0" />
                    {tool}
                  </button>
                );
              }
              return (
                <Badge className="font-mono text-xs" key={tool} variant="neutral">
                  {tool}
                </Badge>
              );
            })}
          </div>
        </ContextSection>
      )}

      {/* Capabilities */}
      <PlainListSection items={context.capabilities} title="Capabilities" />

      {/* Code Files */}
      <PlainListSection items={context.codeFiles} title="Code Files" />

      {/* Functions */}
      <PlainListSection items={context.codeFunctions} title="Functions" />
    </div>
  );
}

function ContextSection({
  title,
  count,
  children,
}: {
  title: string;
  count: number;
  children: React.ReactNode;
}) {
  return (
    <section>
      <div className="mb-1.5 flex items-center justify-between text-xs font-medium   text-muted-foreground">
        <span>{title}</span>
        <span className="font-mono">{count}</span>
      </div>
      {children}
    </section>
  );
}

function NodeRefSection({
  title,
  nodeIds,
  nodeLabelMap,
  activeNodeId,
  accentClass,
  prefix = "",
  onSelectNode,
}: {
  title: string;
  nodeIds: string[];
  nodeLabelMap: Map<string, string>;
  activeNodeId: string | null;
  accentClass: string;
  prefix?: string;
  onSelectNode: (nodeId: string) => void;
}) {
  if (nodeIds.length === 0) return null;
  return (
    <ContextSection count={nodeIds.length} title={title}>
      <div className="flex flex-wrap gap-1">
        {nodeIds.map((nodeId) => {
          const isActive = activeNodeId === nodeId;
          const label = nodeLabelMap.get(nodeId) ?? stripNodePrefix(nodeId);
          return (
            <button
              className={[
                "max-w-full truncate rounded-sm border px-1.5 py-0.5 font-mono text-xs transition-colors",
                isActive
                  ? "border-primary bg-primary text-primary-foreground"
                  : `${accentClass} hover:brightness-115`,
              ].join(" ")}
              key={nodeId}
              onClick={() => onSelectNode(nodeId)}
              title={`Filter paths through ${nodeId}`}
              type="button"
            >
              {prefix}
              {label}
            </button>
          );
        })}
      </div>
    </ContextSection>
  );
}

function PlainListSection({ title, items }: { title: string; items: string[] }) {
  if (items.length === 0) return null;
  return (
    <ContextSection count={items.length} title={title}>
      <div className="space-y-1">
        {items.map((item) => (
          <div
            className="truncate rounded-sm border border-border bg-background px-2 py-1 font-mono text-xs text-foreground"
            key={item}
            title={item}
          >
            {item}
          </div>
        ))}
      </div>
    </ContextSection>
  );
}
