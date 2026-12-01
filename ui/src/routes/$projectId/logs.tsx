import { useEffect, useState } from "react"
import { useInfiniteQuery, useQuery } from "@tanstack/react-query"
import { Link, createFileRoute, stripSearchParams } from "@tanstack/react-router"

import { AttributeSections } from "@/components/span-attributes"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import { Skeleton } from "@/components/ui/skeleton"
import { errorMessage } from "@/lib/error"
import { formatJsonText, formatTime, severityVariant, valueJson } from "@/lib/format"
import { parseLogsSearch, type LogsSearch } from "@/lib/page-search"
import { logsQuery, servicesQuery } from "@/lib/queries"
import type { Range } from "@/lib/search"

export const Route = createFileRoute("/$projectId/logs")({
  validateSearch: parseLogsSearch,
  search: {
    middlewares: [stripSearchParams({ severity: "0", range: "all" })],
  },
  component: LogsPage,
})

const SEVERITIES = [
  { value: "0", label: "All levels" },
  { value: "5", label: "DEBUG+" },
  { value: "9", label: "INFO+" },
  { value: "13", label: "WARN+" },
  { value: "17", label: "ERROR+" },
  { value: "21", label: "FATAL" },
] as const

const RANGES: { value: Range; label: string }[] = [
  { value: "15m", label: "Last 15m" },
  { value: "1h", label: "Last 1h" },
  { value: "24h", label: "Last 24h" },
  { value: "7d", label: "Last 7d" },
  { value: "all", label: "All time" },
]

function LogsPage() {
  const { projectId } = Route.useParams()
  const search = Route.useSearch()
  const navigate = Route.useNavigate()
  const service = search.service ?? ""
  const severity = search.severity ?? "0"
  const range = search.range ?? "all"
  const [q, setQ] = useState(search.q ?? "")
  const [traceId, setTraceId] = useState(search.trace ?? "")
  const [selectedIndex, setSelectedIndex] = useState(0)

  function update(patch: Partial<LogsSearch>) {
    void navigate({
      search: (prev) => ({ ...prev, ...patch }),
      replace: true,
      resetScroll: false,
    })
  }

  useEffect(() => {
    setQ(search.q ?? "")
  }, [search.q])

  useEffect(() => {
    setTraceId(search.trace ?? "")
  }, [search.trace])

  useEffect(() => {
    const handle = window.setTimeout(() => {
      const nextQ = q.trim()
      const nextTrace = traceId.trim()
      if (nextQ === (search.q ?? "") && nextTrace === (search.trace ?? "")) return
      update({ q: nextQ || undefined, trace: nextTrace || undefined })
    }, 250)
    return () => window.clearTimeout(handle)
  }, [q, search.q, search.trace, traceId])

  const filterKey = `${search.q ?? ""}|${search.trace ?? ""}|${service}|${severity}|${range}`
  useEffect(() => {
    setSelectedIndex(0)
  }, [filterKey])

  const services = useQuery(servicesQuery())
  const query = useInfiniteQuery(
    logsQuery({
      q: search.q,
      service: service || undefined,
      traceId: search.trace,
      severityMin: Number(severity) > 0 ? Number(severity) : undefined,
      range,
    }),
  )
  const logs = query.data?.pages.flatMap((page) => page.logs) ?? []
  const total = query.data?.pages[0]?.totalCount
  const selected = logs[selectedIndex] ?? logs[0]

  return (
    <main className="flex h-[calc(100svh-3.5rem)] flex-col bg-background">
      <div className="flex flex-wrap items-center gap-2 border-b border-border/70 bg-card px-4 py-2.5">
        <Input
          value={q}
          onChange={(e) => setQ(e.target.value)}
          placeholder="Search log body…"
          className="w-56"
        />
        <Input
          value={traceId}
          onChange={(e) => setTraceId(e.target.value)}
          placeholder="Trace ID…"
          className="w-64 font-mono text-xs"
        />
        <Select
          value={service || "__all__"}
          onValueChange={(value) => update({ service: value === "__all__" ? undefined : value })}
        >
          <SelectTrigger className="w-44">
            <SelectValue placeholder="All services" />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value="__all__">All services</SelectItem>
            {(services.data?.serviceNames ?? []).map((name) => (
              <SelectItem key={name} value={name}>
                {name}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
        <Select
          value={severity}
          onValueChange={(value) => update({ severity: value === "0" ? undefined : (value as LogsSearch["severity"]) })}
        >
          <SelectTrigger className="w-32">
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            {SEVERITIES.map((item) => (
              <SelectItem key={item.value} value={item.value}>
                {item.label}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
        <Select
          value={range}
          onValueChange={(value) => update({ range: value === "all" ? undefined : (value as Range) })}
        >
          <SelectTrigger className="w-32">
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            {RANGES.map((item) => (
              <SelectItem key={item.value} value={item.value}>
                {item.label}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
      </div>

      {query.isPending ? (
        <div className="grid gap-2 p-4">
          {Array.from({ length: 8 }, (_, index) => (
            <Skeleton key={index} className="h-12 w-full" />
          ))}
        </div>
      ) : query.isError ? (
        <p className="p-6 text-sm text-destructive">{errorMessage(query.error)}</p>
      ) : logs.length === 0 ? (
        <p className="prose-body p-6 text-sm text-muted-foreground">No logs match these filters.</p>
      ) : (
        <div className="grid min-h-0 flex-1 grid-cols-1 md:grid-cols-[26rem_minmax(0,1fr)]">
          <aside className="flex max-h-[38vh] min-h-0 flex-col border-b border-border/70 bg-card md:max-h-none md:border-r md:border-b-0">
            <ul className="min-h-0 flex-1 overflow-y-auto">
              {logs.map((log, index) => {
                const active = selected === log
                const body = formatJsonText(valueJson(log.body))
                return (
                  <li key={`${log.timeNs}-${log.spanId ?? ""}-${index}`}>
                    <button
                      type="button"
                      onClick={() => setSelectedIndex(index)}
                      aria-current={active ? "true" : undefined}
                      className={`grid w-full gap-1 border-b border-border/70 border-l-2 px-3 py-2.5 text-left transition-colors duration-150 ${
                        active ? "border-l-foreground bg-wash-raised" : "border-l-transparent hover:bg-wash-subtle"
                      }`}
                    >
                      <div className="flex items-center justify-between gap-2">
                        <Badge variant={severityVariant(log.severityNumber)}>
                          {log.severityText || "Log"}
                        </Badge>
                        <span className="font-mono text-xs text-muted-foreground">{formatTime(log.timeNs)}</span>
                      </div>
                      <p className="line-clamp-2 font-mono text-xs text-foreground">{body || "(empty body)"}</p>
                      <span className="truncate text-xs text-muted-foreground">{log.serviceName || "unknown"}</span>
                    </button>
                  </li>
                )
              })}
            </ul>
            <div className="flex items-center justify-between gap-2 border-t border-border/70 bg-card px-4 py-2 text-xs text-muted-foreground">
              <span>
                {logs.length.toLocaleString()}
                {total !== undefined ? ` of ${total.toLocaleString()}` : ""}
              </span>
              {query.hasNextPage ? (
                <Button
                  type="button"
                  variant="secondary"
                  size="xs"
                  disabled={query.isFetchingNextPage}
                  onClick={() => void query.fetchNextPage()}
                >
                  {query.isFetchingNextPage ? "Loading…" : "Load more"}
                </Button>
              ) : null}
            </div>
          </aside>
          {selected ? (
            <div className="min-h-0 overflow-y-auto p-5">
              <div className="grid gap-5">
                <div className="flex flex-wrap items-center justify-between gap-3 border-b border-border/70 pb-4">
                  <div className="flex items-center gap-2">
                    <Badge variant={severityVariant(selected.severityNumber)}>
                      {selected.severityText || "Log"}
                    </Badge>
                    <span className="text-xs text-muted-foreground">
                      {selected.serviceName || "unknown"} · {formatTime(selected.timeNs)}
                    </span>
                  </div>
                  {selected.traceId ? (
                    <Button variant="secondary" size="sm" asChild>
                      <Link to="/$projectId/traces/$traceId" params={{ projectId, traceId: selected.traceId }}>
                        View trace
                      </Link>
                    </Button>
                  ) : null}
                </div>

                <section className="grid gap-2">
                  <h3 className="pixel-label text-xs text-muted-foreground">Body</h3>
                  <pre className="max-h-72 overflow-auto rounded-md border border-border bg-code-surface p-3 font-mono text-xs whitespace-pre-wrap text-code-fg">
                    {formatJsonText(valueJson(selected.body)) || "(empty)"}
                  </pre>
                </section>

                {selected.traceId || selected.spanId ? (
                  <dl className="grid grid-cols-1 gap-3 text-xs sm:grid-cols-2">
                    {selected.traceId ? (
                      <div>
                        <dt className="pixel-label text-muted-foreground">Trace ID</dt>
                        <dd className="mt-1 truncate font-mono text-foreground">{selected.traceId}</dd>
                      </div>
                    ) : null}
                    {selected.spanId ? (
                      <div>
                        <dt className="pixel-label text-muted-foreground">Span ID</dt>
                        <dd className="mt-1 truncate font-mono text-foreground">{selected.spanId}</dd>
                      </div>
                    ) : null}
                  </dl>
                ) : null}

                <AttributeSections attributes={selected.attributes} resource={selected.resourceAttributes} />
              </div>
            </div>
          ) : null}
        </div>
      )}
    </main>
  )
}
