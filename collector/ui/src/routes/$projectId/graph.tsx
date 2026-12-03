import { useEffect, useMemo, useState } from "react"
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"
import { createFileRoute, stripSearchParams } from "@tanstack/react-router"
import {
  AlertTriangleIcon,
  Code2Icon,
  GitBranchIcon,
  Maximize2Icon,
  RefreshCwIcon,
  SearchIcon,
  SparklesIcon,
  WrenchIcon,
  XIcon,
} from "lucide-react"

import { ExecutionGraphCanvas } from "@/components/graph/execution-graph-canvas"
import {
  type EdgeFilterMode,
  filterEdgesByMode,
  formatCompactCount,
  formatDurationMs,
  formatPercent,
  formatScore,
  stripNodePrefix,
} from "@/components/graph/graph-layout"
import { PathInspector } from "@/components/graph/path-inspector"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { Skeleton } from "@/components/ui/skeleton"
import type { CodebaseContext, GraphPath } from "@/gen/v1/graph_pb"
import { graphClient } from "@/lib/connect"
import { errorMessage } from "@/lib/error"
import { parseGraphSearch, type GraphSearch } from "@/lib/page-search"
import { graphQuery, listPathsQuery, servicesQuery } from "@/lib/queries"

export const Route = createFileRoute("/$projectId/graph")({
  validateSearch: parseGraphSearch,
  search: {
    middlewares: [stripSearchParams({ edges: "all", tab: "paths" })],
  },
  component: GraphPage,
})

type LeftTab = "paths" | "context"

const EDGE_FILTER_OPTIONS: { value: EdgeFilterMode; label: string }[] = [
  { value: "all", label: "All edges" },
  { value: "flow", label: "Flow + Loops" },
  { value: "hierarchy", label: "Hierarchy" },
]

function GraphPage() {
  const search = Route.useSearch()
  const navigate = Route.useNavigate()
  const queryClient = useQueryClient()
  const service = search.service ?? ""
  const edgeFilter: EdgeFilterMode = search.edges ?? "all"
  const leftTab: LeftTab = search.tab ?? "paths"
  const selectedPathId = search.path ?? null
  const filterNodeId = search.node ?? null
  const [searchQuery, setSearchQuery] = useState(search.q ?? "")
  const [fitViewTrigger, setFitViewTrigger] = useState(0)
  const [amendFeedback, setAmendFeedback] = useState<string | null>(null)

  function update(patch: Partial<GraphSearch>) {
    void navigate({
      search: (prev) => ({ ...prev, ...patch }),
      replace: true,
      resetScroll: false,
    })
  }

  useEffect(() => {
    setSearchQuery(search.q ?? "")
  }, [search.q])

  useEffect(() => {
    const handle = window.setTimeout(() => {
      const next = searchQuery.trim()
      if (next === (search.q ?? "")) return
      update({ q: next || undefined })
    }, 250)
    return () => window.clearTimeout(handle)
  }, [search.q, searchQuery])

  const allServicesQuery = useQuery(servicesQuery())
  const graphRes = useQuery(graphQuery(service || undefined, 200))
  const filteredPathsRes = useQuery({
    ...listPathsQuery(service || undefined, filterNodeId || undefined, 200),
    enabled: filterNodeId !== null,
  })

  const amendMutation = useMutation({
    mutationFn: () => graphClient.rebuildGraph({}),
    onSuccess: async (report) => {
      const amended = Number(report.amendedTraces)
      setAmendFeedback(
        amended > 0 ? `+${amended} amended (rev #${report.revision})` : `Up to date (rev #${report.revision})`,
      )
      await queryClient.invalidateQueries({ queryKey: ["graph"] })
      window.setTimeout(() => setAmendFeedback(null), 3500)
    },
  })

  const graph = graphRes.data
  const nodes = useMemo(() => graph?.nodes ?? [], [graph])
  const allEdges = useMemo(() => graph?.edges ?? [], [graph])
  const visibleEdges = useMemo(
    () => filterEdgesByMode(allEdges, edgeFilter),
    [allEdges, edgeFilter],
  )
  const context = graph?.context

  // Combine services discovered in graph context + trace service list so the dropdown stays complete.
  const serviceOptions = useMemo(() => {
    const set = new Set<string>()
    for (const svc of allServicesQuery.data?.serviceNames ?? []) set.add(svc)
    for (const svc of context?.services ?? []) set.add(svc)
    return Array.from(set).sort((a, b) => a.localeCompare(b))
  }, [allServicesQuery.data?.serviceNames, context?.services])

  const basePaths: GraphPath[] = useMemo(() => {
    if (filterNodeId && filteredPathsRes.data) {
      return filteredPathsRes.data.paths
    }
    const paths = graph?.paths ?? []
    if (filterNodeId) {
      return paths.filter((p) => p.nodeIds.includes(filterNodeId))
    }
    return paths
  }, [filterNodeId, filteredPathsRes.data, graph])

  const visiblePaths = useMemo(() => {
    const q = searchQuery.trim().toLowerCase()
    if (!q) return basePaths
    return basePaths.filter(
      (p) =>
        p.signature.toLowerCase().includes(q) ||
        p.collapsedSignature.toLowerCase().includes(q) ||
        p.services.some((s) => s.toLowerCase().includes(q)) ||
        p.nodeIds.some((n) => n.toLowerCase().includes(q)),
    )
  }, [basePaths, searchQuery])

  const selectedPath = useMemo(() => {
    if (!selectedPathId) return null
    return (
      basePaths.find((p) => p.pathId === selectedPathId) ??
      graph?.paths.find((p) => p.pathId === selectedPathId) ??
      null
    )
  }, [selectedPathId, basePaths, graph])

  const nodeLabelMap = useMemo(() => {
    const map = new Map<string, string>()
    for (const n of nodes) map.set(n.nodeId, n.label)
    return map
  }, [nodes])

  const totalTraces = Number(context?.totalTraces ?? 0n)

  function handleServiceChange(value: string) {
    const nextService = value === "__all__" ? "" : value
    update({
      service: nextService || undefined,
      path: undefined,
      node: undefined,
    })
  }

  function handleNodeClick(nodeId: string) {
    update({
      node: filterNodeId === nodeId ? undefined : nodeId,
      tab: undefined,
    })
  }

  function handleClearSelection() {
    update({ path: undefined, node: undefined })
  }

  return (
    <main className="obs-metrics flex h-[calc(100svh-3.5rem)] flex-col overflow-hidden bg-background">
      {/* Top Toolbar */}
      <div className="flex shrink-0 flex-wrap items-center justify-between gap-2 border-b border-border bg-card px-3.5 py-2">
        <div className="flex flex-wrap items-center gap-2">
          <Select value={service || "__all__"} onValueChange={handleServiceChange}>
            <SelectTrigger className="h-8 w-[210px] border-border bg-background font-mono text-xs">
              <SelectValue placeholder="All services" />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value="__all__">All services</SelectItem>
              {serviceOptions.map((svc) => (
                <SelectItem key={svc} value={svc} className="font-mono text-xs">
                  {svc}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>

          {/* Edge filter toggle */}
          <div className="inline-flex h-8 items-center rounded-[2px] border border-border bg-background p-0.5">
            {EDGE_FILTER_OPTIONS.map((opt) => (
              <button
                key={opt.value}
                type="button"
                onClick={() => update({ edges: opt.value === "all" ? undefined : opt.value })}
                className={[
                  "h-full rounded-[1px] px-2.5 text-xs transition-colors",
                  edgeFilter === opt.value
                    ? "bg-primary font-medium text-primary-foreground"
                    : "text-muted-foreground hover:text-foreground",
                ].join(" ")}
              >
                {opt.label}
              </button>
            ))}
          </div>

          {/* Live graph metadata badge */}
          {context && (
            <div className="hidden items-center gap-1.5 rounded-[2px] border border-border bg-background px-2.5 py-1 font-mono text-[11px] text-muted-foreground lg:inline-flex">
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
            <span className="rounded-[2px] border border-success/40 bg-success/10 px-2 py-1 font-mono text-[11px] text-success">
              {amendFeedback}
            </span>
          )}
          {(selectedPathId || filterNodeId) && (
            <Button variant="outline" size="sm" onClick={handleClearSelection}>
              <XIcon className="size-3.5" />
              Clear path
            </Button>
          )}
          <Button
            variant="secondary"
            size="sm"
            onClick={() => setFitViewTrigger((n) => n + 1)}
            disabled={nodes.length === 0}
          >
            <Maximize2Icon className="size-3.5" />
            Fit view
          </Button>
          <Button
            variant="default"
            size="sm"
            onClick={() => amendMutation.mutate()}
            disabled={amendMutation.isPending}
          >
            <RefreshCwIcon className={amendMutation.isPending ? "size-3.5 animate-spin" : "size-3.5"} />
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
              type="button"
              onClick={() => update({ tab: undefined })}
              className={[
                "inline-flex h-7 items-center justify-center gap-1.5 rounded-[2px] text-xs font-medium transition-colors",
                leftTab === "paths"
                  ? "bg-primary text-primary-foreground"
                  : "text-muted-foreground hover:text-foreground",
              ].join(" ")}
            >
              <GitBranchIcon className="size-3.5" />
              Paths ({visiblePaths.length})
            </button>
            <button
              type="button"
              onClick={() => update({ tab: "context" })}
              className={[
                "inline-flex h-7 items-center justify-center gap-1.5 rounded-[2px] text-xs font-medium transition-colors",
                leftTab === "context"
                  ? "bg-primary text-primary-foreground"
                  : "text-muted-foreground hover:text-foreground",
              ].join(" ")}
            >
              <Code2Icon className="size-3.5" />
              Codebase Context
            </button>
          </div>

          {leftTab === "paths" ? (
            <div className="flex min-h-0 flex-1 flex-col">
              <div className="space-y-2 border-b border-border p-2.5">
                <div className="relative">
                  <SearchIcon className="pointer-events-none absolute top-1/2 left-2.5 size-3.5 -translate-y-1/2 text-muted-foreground" />
                  <Input
                    value={searchQuery}
                    onChange={(e) => setSearchQuery(e.target.value)}
                    placeholder="Filter paths by node or signature…"
                    className="h-8 border-border bg-background pl-8 font-mono text-xs"
                  />
                </div>
                {filterNodeId && (
                  <div className="flex items-center justify-between gap-2 rounded-[2px] border border-warning/50 bg-warning/10 px-2 py-1 text-[11px] text-warning">
                    <span className="truncate font-mono">
                      Node: {nodeLabelMap.get(filterNodeId) ?? stripNodePrefix(filterNodeId)}
                    </span>
                    <button
                      type="button"
                      onClick={() => update({ node: undefined })}
                      aria-label="Clear node filter"
                      className="shrink-0 hover:text-foreground"
                    >
                      <XIcon className="size-3" />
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
                  <div className="rounded-[2px] border border-dashed border-border bg-background/50 p-6 text-center text-xs text-muted-foreground">
                    {nodes.length === 0
                      ? "No traces in execution graph yet. Click Amend graph."
                      : "No paths match the current filter."}
                  </div>
                ) : (
                  <div className="space-y-1.5">
                    {visiblePaths.map((path) => {
                      const isSelected = selectedPathId === path.pathId
                      const share = totalTraces > 0 ? Number(path.traceCount) / totalTraces : 0
                      return (
                        <button
                          key={path.pathId}
                          type="button"
                          onClick={() =>
                            update({
                              path: selectedPathId === path.pathId ? undefined : path.pathId,
                            })
                          }
                          className={[
                            "w-full rounded-[2px] border p-2.5 text-left transition-colors",
                            isSelected
                              ? "border-primary bg-wash-raised"
                              : "border-border bg-background hover:border-foreground/50 hover:bg-wash-subtle",
                          ].join(" ")}
                        >
                          {/* Compact arrow preview */}
                          <div className="flex items-start justify-between gap-1.5">
                            <p
                              title={path.collapsedSignature}
                              className="line-clamp-2 font-mono text-[11px] leading-snug text-foreground"
                            >
                              {path.collapsedSignature.replaceAll(" -> ", " → ")}
                            </p>
                            {path.hasLoops && (
                              <span
                                title={`${path.loopCount} loop transitions`}
                                className="inline-flex shrink-0 items-center gap-0.5 rounded-[2px] border border-warning/40 bg-warning/10 px-1 py-0.5 font-mono text-[10px] leading-none text-warning"
                              >
                                ↻ {path.loopCount}
                              </span>
                            )}
                          </div>

                          {/* Share bar */}
                          <div className="mt-2 flex items-center gap-2">
                            <div className="h-1 flex-1 overflow-hidden rounded-[1px] bg-card">
                              <div
                                className={isSelected ? "h-full bg-primary" : "h-full bg-info/80"}
                                style={{ width: `${Math.min(100, Math.max(3, share * 100))}%` }}
                              />
                            </div>
                            <span className="shrink-0 font-mono text-[10px] text-foreground">
                              {formatCompactCount(path.traceCount)} ({formatPercent(share)})
                            </span>
                          </div>

                          {/* Stats row */}
                          <div className="mt-1.5 flex flex-wrap items-center justify-between gap-1 font-mono text-[10px] text-muted-foreground">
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
                                <AlertTriangleIcon className="size-2.5" />
                                {formatCompactCount(path.errorCount)}
                              </span>
                            )}
                          </div>
                        </button>
                      )
                    })}
                  </div>
                )}
              </div>
            </div>
          ) : (
            <CodebaseContextRail
              context={context}
              nodeLabelMap={nodeLabelMap}
              activeService={service}
              activeNodeId={filterNodeId}
              onSelectService={(svc) => handleServiceChange(svc === service ? "__all__" : svc)}
              onSelectNode={(nodeId) => {
                update({ node: nodeId, tab: undefined })
              }}
            />
          )}
        </aside>

        {/* Center Canvas */}
        <section className="relative min-w-0 flex-1 bg-background">
          {graphRes.isError ? (
            <div className="flex h-full items-center justify-center p-6">
              <div className="max-w-md rounded-[2px] border border-destructive/40 bg-card p-4 text-xs text-destructive">
                Failed to load execution graph: {errorMessage(graphRes.error)}
              </div>
            </div>
          ) : graphRes.isPending ? (
            <div className="flex h-full items-center justify-center">
              <div className="space-y-2 text-center">
                <RefreshCwIcon className="mx-auto size-5 animate-spin text-muted-foreground" />
                <p className="text-xs text-muted-foreground">Loading execution graph…</p>
              </div>
            </div>
          ) : nodes.length === 0 ? (
            <div className="flex h-full items-center justify-center p-6">
              <div className="max-w-sm rounded-[2px] border border-border bg-card p-5 text-center">
                <GitBranchIcon className="mx-auto mb-2 size-6 text-muted-foreground" />
                <h2 className="text-sm font-medium text-foreground">No execution graph nodes</h2>
                <p className="mt-1 text-xs text-muted-foreground">
                  Ingest traces or run an amendment pass to build the unified execution graph.
                </p>
                <Button
                  className="mt-3"
                  size="sm"
                  onClick={() => amendMutation.mutate()}
                  disabled={amendMutation.isPending}
                >
                  <RefreshCwIcon className="size-3.5" />
                  Amend graph now
                </Button>
              </div>
            </div>
          ) : (
            <ExecutionGraphCanvas
              nodes={nodes}
              edges={visibleEdges}
              selectedPath={selectedPath}
              filterNodeId={filterNodeId}
              fitViewTrigger={fitViewTrigger}
              onNodeClick={handleNodeClick}
            />
          )}
        </section>

        {/* Right Inspector Panel (visible when a path is selected) */}
        {selectedPathId && (
          <PathInspector
            pathId={selectedPathId}
            onClose={() => update({ path: undefined })}
          />
        )}
      </div>
    </main>
  )
}

function CodebaseContextRail({
  context,
  nodeLabelMap,
  activeService,
  activeNodeId,
  onSelectService,
  onSelectNode,
}: {
  context: CodebaseContext | undefined
  nodeLabelMap: Map<string, string>
  activeService: string
  activeNodeId: string | null
  onSelectService: (service: string) => void
  onSelectNode: (nodeId: string) => void
}) {
  if (!context) {
    return (
      <div className="p-4 text-xs text-muted-foreground">No codebase context loaded yet.</div>
    )
  }

  return (
    <div className="min-h-0 flex-1 space-y-4 overflow-y-auto p-3">
      {/* Totals summary */}
      <div className="grid grid-cols-3 gap-1.5">
        <div className="rounded-[2px] border border-border bg-background p-2">
          <div className="text-[10px] text-muted-foreground">Traces</div>
          <div className="font-mono text-xs font-semibold text-foreground">
            {formatCompactCount(context.totalTraces)}
          </div>
        </div>
        <div className="rounded-[2px] border border-border bg-background p-2">
          <div className="text-[10px] text-muted-foreground">Spans</div>
          <div className="font-mono text-xs font-semibold text-foreground">
            {formatCompactCount(context.totalSpans)}
          </div>
        </div>
        <div className="rounded-[2px] border border-border bg-background p-2">
          <div className="text-[10px] text-muted-foreground">Paths</div>
          <div className="font-mono text-xs font-semibold text-foreground">
            {formatCompactCount(context.totalPaths)}
          </div>
        </div>
      </div>

      {/* Services */}
      <ContextSection title="Services" count={context.services.length}>
        <div className="flex flex-wrap gap-1">
          {context.services.map((svc) => (
            <button
              key={svc}
              type="button"
              onClick={() => onSelectService(svc)}
              className={[
                "rounded-[2px] border px-2 py-0.5 font-mono text-[11px] transition-colors",
                activeService === svc
                  ? "border-primary bg-primary text-primary-foreground"
                  : "border-border bg-background text-foreground hover:border-foreground/50",
              ].join(" ")}
            >
              {svc}
            </button>
          ))}
        </div>
      </ContextSection>

      {/* Entrypoints */}
      <NodeRefSection
        title="Entrypoints"
        nodeIds={context.entrypoints}
        nodeLabelMap={nodeLabelMap}
        activeNodeId={activeNodeId}
        accentClass="border-info/40 bg-info/10 text-info"
        onSelectNode={onSelectNode}
      />

      {/* Exits / Outputs */}
      <NodeRefSection
        title="Exits / Outputs"
        nodeIds={context.exits}
        nodeLabelMap={nodeLabelMap}
        activeNodeId={activeNodeId}
        accentClass="border-[#e08abf]/40 bg-[#e08abf]/10 text-[#e08abf]"
        onSelectNode={onSelectNode}
      />

      {/* Loop Nodes */}
      <NodeRefSection
        title="Loop Nodes"
        nodeIds={context.loopNodes}
        nodeLabelMap={nodeLabelMap}
        activeNodeId={activeNodeId}
        accentClass="border-warning/40 bg-warning/10 text-warning"
        prefix="↻ "
        onSelectNode={onSelectNode}
      />

      {/* Models */}
      {context.models.length > 0 && (
        <ContextSection title="Models" count={context.models.length}>
          <div className="space-y-1">
            {context.models.map((model) => (
              <div
                key={model}
                className="flex items-center gap-1.5 truncate rounded-[2px] border border-border bg-background px-2 py-1 font-mono text-[11px] text-foreground"
                title={model}
              >
                <SparklesIcon className="size-3 shrink-0 text-info" />
                <span className="truncate">{model}</span>
              </div>
            ))}
          </div>
        </ContextSection>
      )}

      {/* Tools */}
      {context.tools.length > 0 && (
        <ContextSection title="Tools" count={context.tools.length}>
          <div className="flex flex-wrap gap-1">
            {context.tools.map((tool) => {
              const candidateNodeId = `tool:${tool}`
              const clickable = nodeLabelMap.has(candidateNodeId)
              if (clickable) {
                return (
                  <button
                    key={tool}
                    type="button"
                    onClick={() => onSelectNode(candidateNodeId)}
                    className={[
                      "inline-flex items-center gap-1 rounded-[2px] border px-1.5 py-0.5 font-mono text-[11px] transition-colors",
                      activeNodeId === candidateNodeId
                        ? "border-primary bg-primary text-primary-foreground"
                        : "border-[#4cc59a]/40 bg-[#4cc59a]/10 text-[#4cc59a] hover:border-[#4cc59a]",
                    ].join(" ")}
                  >
                    <WrenchIcon className="size-2.5 shrink-0" />
                    {tool}
                  </button>
                )
              }
              return (
                <Badge key={tool} variant="neutral" className="font-mono text-[11px]">
                  {tool}
                </Badge>
              )
            })}
          </div>
        </ContextSection>
      )}

      {/* Capabilities */}
      <PlainListSection title="Capabilities" items={context.capabilities} />

      {/* Code Files */}
      <PlainListSection title="Code Files" items={context.codeFiles} />

      {/* Functions */}
      <PlainListSection title="Functions" items={context.codeFunctions} />
    </div>
  )
}

function ContextSection({
  title,
  count,
  children,
}: {
  title: string
  count: number
  children: React.ReactNode
}) {
  return (
    <section>
      <div className="mb-1.5 flex items-center justify-between text-[10px] font-medium uppercase tracking-wider text-muted-foreground">
        <span>{title}</span>
        <span className="font-mono">{count}</span>
      </div>
      {children}
    </section>
  )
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
  title: string
  nodeIds: string[]
  nodeLabelMap: Map<string, string>
  activeNodeId: string | null
  accentClass: string
  prefix?: string
  onSelectNode: (nodeId: string) => void
}) {
  if (nodeIds.length === 0) return null
  return (
    <ContextSection title={title} count={nodeIds.length}>
      <div className="flex flex-wrap gap-1">
        {nodeIds.map((nodeId) => {
          const isActive = activeNodeId === nodeId
          const label = nodeLabelMap.get(nodeId) ?? stripNodePrefix(nodeId)
          return (
            <button
              key={nodeId}
              type="button"
              title={`Filter paths through ${nodeId}`}
              onClick={() => onSelectNode(nodeId)}
              className={[
                "max-w-full truncate rounded-[2px] border px-1.5 py-0.5 font-mono text-[11px] transition-colors",
                isActive
                  ? "border-primary bg-primary text-primary-foreground"
                  : `${accentClass} hover:brightness-115`,
              ].join(" ")}
            >
              {prefix}
              {label}
            </button>
          )
        })}
      </div>
    </ContextSection>
  )
}

function PlainListSection({ title, items }: { title: string; items: string[] }) {
  if (items.length === 0) return null
  return (
    <ContextSection title={title} count={items.length}>
      <div className="space-y-1">
        {items.map((item) => (
          <div
            key={item}
            title={item}
            className="truncate rounded-[2px] border border-border bg-background px-2 py-1 font-mono text-[11px] text-foreground"
          >
            {item}
          </div>
        ))}
      </div>
    </ContextSection>
  )
}
