import { useState } from "react";

import { Button } from "@/components/ui/button";
import { DateTime } from "@/components/ui/datetime";
import { EmptyState } from "@/components/ui/empty-state";
import { Icon } from "@/components/ui/icons";
import { LoadingState } from "@/components/ui/spinner";
import { useSessionDetail } from "@/hooks/use-sessions";
import { useTracesList } from "@/hooks/use-traces";
import { formatCost, formatDuration, formatNumber } from "@/lib/formatters";

export function RunDetail({
  sessionId,
  projectId,
  onClose,
  onOpenTrace,
}: {
  sessionId: string;
  projectId: string;
  onClose: () => void;
  onOpenTrace: (traceId: string) => void;
}) {
  const [page, setPage] = useState(1);
  const run = useSessionDetail(sessionId);
  const traces = useTracesList({
    filters: { session: sessionId },
    ordering: "start_time_ns",
    page,
    pageSize: 25,
    project_id: projectId,
  });
  const summary = run.data;
  const duration =
    summary?.firstSpanNs != null &&
    summary.lastSpanNs != null &&
    summary.lastSpanNs >= summary.firstSpanNs
      ? formatDuration((summary.lastSpanNs - summary.firstSpanNs) / 1_000_000)
      : null;

  return (
    <>
      <header className="flex shrink-0 items-start gap-2 border-b border-border/70 px-3 py-2">
        <Button aria-label="Close run" onClick={onClose} size="icon-sm" variant="ghost">
          <Icon.close />
        </Button>
        <div className="min-w-0 space-y-1 pt-1">
          <h2 className="break-words text-sm font-medium">
            {summary?.name || summary?.externalId || "Run"}
          </h2>
          {summary && (
            <div className="flex flex-wrap gap-x-3 gap-y-1 text-xs text-muted-foreground">
              <span>
                {summary.traceCount} {summary.traceCount === 1 ? "trace" : "traces"}
              </span>
              {duration && <span>{duration}</span>}
              {summary.totalTokens != null && (
                <span>{formatNumber(summary.totalTokens)} tokens</span>
              )}
              {summary.totalCost != null && <span>{formatCost(summary.totalCost)}</span>}
              {summary.model && <span>{summary.model}</span>}
            </div>
          )}
        </div>
      </header>
      <div className="min-h-0 flex-1 overflow-y-auto scroll-fade-y p-3">
        {traces.isPending ? (
          <LoadingState label="Loading run traces" />
        ) : traces.isError && !traces.data ? (
          <EmptyState
            action={
              <Button onClick={() => void traces.refetch()} size="sm" variant="secondary">
                Retry
              </Button>
            }
            icon={Icon.warning}
            size="compact"
            title="Couldn’t load run traces"
          />
        ) : !traces.data?.results.length ? (
          <EmptyState icon={Icon.observability} size="compact" title="No traces recorded" />
        ) : (
          <section aria-label="Run traces">
            <h3 className="px-2 pb-2 text-xs font-medium text-muted-foreground">Traces</h3>
            <ol className="divide-y divide-border/70">
              {traces.data.results.map((trace) => (
                <li key={trace.traceId}>
                  <button
                    className="flex min-h-10 w-full items-center gap-2 rounded-sm px-2 text-left text-xs outline-none hover:bg-wash-raised focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring"
                    onClick={() => onOpenTrace(trace.traceId)}
                    type="button"
                  >
                    {trace.error || trace.statusCode === 2 ? (
                      <Icon.warning
                        aria-label="Failed"
                        className="size-4 shrink-0 text-destructive"
                      />
                    ) : (
                      <Icon.observability
                        aria-hidden
                        className="size-4 shrink-0 text-muted-foreground"
                      />
                    )}
                    <span className="min-w-0 flex-1">
                      <span className="block truncate font-medium">
                        {trace.operation || trace.serviceName || trace.traceId}
                      </span>
                      {(trace.error || trace.model) && (
                        <span className="block truncate text-muted-foreground">
                          {trace.error || trace.model}
                        </span>
                      )}
                    </span>
                    <DateTime
                      className="hidden shrink-0 text-muted-foreground sm:inline"
                      compact
                      value={trace.startTimeNs > 0 ? trace.startTimeNs / 1_000_000 : null}
                    />
                    <span className="shrink-0 tabular-nums text-muted-foreground">
                      {trace.durationNs != null && trace.durationNs > 0
                        ? formatDuration(trace.durationNs / 1_000_000)
                        : "—"}
                    </span>
                    <Icon.chevronRight
                      aria-hidden
                      className="size-3 shrink-0 text-muted-foreground"
                    />
                  </button>
                </li>
              ))}
            </ol>
            {(page > 1 || traces.data.next) && (
              <div className="mt-3 flex justify-end gap-2">
                <Button
                  disabled={page === 1}
                  onClick={() => setPage(page - 1)}
                  size="xs"
                  variant="secondary"
                >
                  Previous
                </Button>
                <Button
                  disabled={!traces.data.next}
                  onClick={() => setPage(page + 1)}
                  size="xs"
                  variant="secondary"
                >
                  Next
                </Button>
              </div>
            )}
          </section>
        )}
      </div>
    </>
  );
}
