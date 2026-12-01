import { useInfiniteQuery } from "@tanstack/react-query"
import { createFileRoute, useNavigate, useSearch } from "@tanstack/react-router"

import { Filters } from "@/components/filters"
import { TracePanel } from "@/components/trace-panel"
import { Button } from "@/components/ui/button"
import { Skeleton } from "@/components/ui/skeleton"
import type { SpanRow } from "@/gen/v1/trace_pb"
import { errorMessage } from "@/lib/error"
import { formatDuration, formatTime } from "@/lib/format"
import { tracesQuery } from "@/lib/queries"

export const Route = createFileRoute("/$projectId/traces/")({
  component: TracesPage,
})

function TracesPage() {
  const search = useSearch({ from: "/$projectId/traces" })
  const navigate = useNavigate({ from: "/$projectId/traces" })
  const traces = useInfiniteQuery(tracesQuery(search))
  const rows = traces.data?.pages.flatMap((page) => page.rows) ?? []
  const total = traces.data?.pages[0]?.totalCount
  const selectedId = search.trace ?? rows[0]?.span?.traceId
  const slowAt = percentile(rows.map((row) => row.span?.durationNs ?? 0n), 0.75)

  function openTrace(traceId: string) {
    void navigate({
      search: (prev) => ({ ...prev, trace: traceId }),
      replace: true,
      resetScroll: false,
    })
  }

  return (
    <main className="flex h-[calc(100svh-3.5rem)] flex-col bg-background">
      <Filters />
      {traces.isPending ? (
        <div className="grid gap-2 p-4">
          {Array.from({ length: 8 }, (_, index) => (
            <Skeleton key={index} className="h-12 w-full" />
          ))}
        </div>
      ) : traces.isError ? (
        <p className="p-6 text-sm text-destructive">{errorMessage(traces.error)}</p>
      ) : rows.length === 0 ? (
        <p className="prose-body p-6 text-sm text-muted-foreground">No traces match these filters.</p>
      ) : (
        <div className="grid min-h-0 flex-1 grid-cols-1 md:grid-cols-[17.5rem_minmax(0,1fr)]">
          <aside className="flex max-h-[38vh] min-h-0 flex-col border-b border-border/70 bg-card md:max-h-none md:border-r md:border-b-0">
            <ul className="min-h-0 flex-1 overflow-y-auto">
              {rows.map((row) => {
                const traceId = row.span?.traceId
                if (!traceId || !row.span) return null
                const selected = traceId === selectedId
                const word = traceWord(row, slowAt)
                return (
                  <li key={row.span.spanId || traceId}>
                    <button
                      type="button"
                      onClick={() => openTrace(traceId)}
                      aria-current={selected ? "true" : undefined}
                      className={`grid w-full grid-cols-[minmax(0,1fr)_auto] gap-x-3 border-b border-border/70 border-l-2 px-3 py-2.5 text-left transition-colors duration-150 ${
                        selected ? "border-l-foreground bg-wash-raised" : "border-l-transparent hover:bg-wash-subtle"
                      }`}
                    >
                      <span className="truncate text-sm font-medium text-foreground">{row.span.name}</span>
                      <span className="font-mono text-xs text-foreground">{formatDuration(row.span.durationNs)}</span>
                      <span className="truncate text-xs text-muted-foreground">
                        {row.usage?.model || row.span.serviceName || "unknown"} · {formatTime(row.span.startTimeNs)}
                      </span>
                      <span
                        className={`text-right text-xs ${
                          word === "Error"
                            ? "text-destructive"
                            : word === "Slow"
                              ? "text-warning"
                              : "text-success"
                        }`}
                      >
                        {word === "Error" ? "×" : word === "Slow" ? "△" : "✓"} {word}
                      </span>
                    </button>
                  </li>
                )
              })}
            </ul>
            <div className="flex items-center justify-between gap-2 border-t border-border/70 bg-card px-4 py-2 text-xs text-muted-foreground">
              <span>
                {rows.length.toLocaleString()}
                {total !== undefined ? ` of ${total.toLocaleString()}` : ""}
              </span>
              {traces.hasNextPage ? (
                <Button
                  type="button"
                  variant="secondary"
                  size="xs"
                  disabled={traces.isFetchingNextPage}
                  onClick={() => void traces.fetchNextPage()}
                >
                  {traces.isFetchingNextPage ? "Loading…" : "Load more"}
                </Button>
              ) : null}
            </div>
          </aside>
          {selectedId ? (
            <div className="min-h-0 min-w-0">
              <TracePanel key={selectedId} traceId={selectedId} />
            </div>
          ) : null}
        </div>
      )}
    </main>
  )
}

function traceWord(row: SpanRow, slowAt: bigint): string {
  if (row.span?.statusCode === 2) return "Error"
  if ((row.span?.durationNs ?? 0n) >= slowAt && slowAt > 0n) return "Slow"
  return "OK"
}

function percentile(values: bigint[], ratio: number): bigint {
  if (values.length === 0) return 0n
  const sorted = [...values].sort((a, b) => (a < b ? -1 : a > b ? 1 : 0))
  return sorted[Math.min(sorted.length - 1, Math.floor((sorted.length - 1) * ratio))] ?? 0n
}
