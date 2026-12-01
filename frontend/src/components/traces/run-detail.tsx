import { useState } from "react";

import { Button } from "@/components/ui/button";
import { DateTime } from "@/components/ui/datetime";
import { EmptyState } from "@/components/ui/empty-state";
import { Icon } from "@/components/ui/icons";
import { LoadingState } from "@/components/ui/spinner";
import { useSessionDetail } from "@/hooks/use-sessions";
import { useTracesList } from "@/hooks/use-traces";
import { formatCost, formatDuration, formatNumber } from "@/lib/formatters";

const PAGE_SIZE = 25;

export function RunDetail({
  onClose,
  onOpenTrace,
  projectId,
  sessionId,
}: {
  onClose: () => void;
  onOpenTrace: (traceId: string) => void;
  projectId: string;
  sessionId: string;
}) {
  const [page, setPage] = useState(1);
  const { data: run } = useSessionDetail(sessionId);
  const traces = useTracesList({
    filters: { session: sessionId },
    ordering: "start_time_ns",
    page,
    pageSize: PAGE_SIZE,
    project_id: projectId,
  });
  const { firstSpanNs: first, lastSpanNs: last } = run ?? {};
  const facts = run && [
    `${formatNumber(run.traceCount)} ${run.traceCount === 1 ? "trace" : "traces"}`,
    first != null && last != null && last >= first && formatDuration((last - first) / 1e6),
    run.totalTokens != null && `${formatNumber(run.totalTokens)} tokens`,
    run.totalCost != null && formatCost(run.totalCost),
    run.model,
  ];

  return (
    <>
      <header className="flex shrink-0 items-start gap-2 border-b border-border/70 px-3 py-2">
        <Button aria-label="Close run" onClick={onClose} size="icon-sm" variant="ghost">
          <Icon.close />
        </Button>
        <div className="min-w-0 space-y-1 pt-1">
          <h2 className="break-words text-sm font-medium">
            {run?.name || run?.externalId || "Run"}
          </h2>
          <div className="flex flex-wrap gap-x-3 gap-y-1 text-xs text-muted-foreground">
            {facts?.filter(Boolean).map((fact) => (
              <span key={String(fact)}>{fact}</span>
            ))}
          </div>
        </div>
      </header>
      <div className="min-h-0 flex-1 overflow-y-auto scroll-fade-y p-3">
        {traces.isLoading ? (
          <LoadingState label="Loading run traces" />
        ) : traces.error && !traces.data ? (
          <EmptyState
            action={
              <Button onClick={() => traces.refetch()} size="sm" variant="secondary">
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
              {traces.data.results.map((trace) => {
                const failed = !!trace.error || trace.statusCode === 2;
                const detail = trace.error || trace.model;
                return (
                  <li key={trace.traceId}>
                    <button
                      className="flex min-h-10 w-full items-center gap-2 rounded-sm px-2 text-left text-xs outline-none hover:bg-wash-raised focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring"
                      onClick={() => onOpenTrace(trace.traceId)}
                      type="button"
                    >
                      {failed ? (
                        <Icon.warning aria-label="Failed" className="size-4 text-destructive" />
                      ) : (
                        <Icon.observability aria-hidden className="size-4 text-muted-foreground" />
                      )}
                      <span className="min-w-0 flex-1">
                        <span className="block truncate font-medium">
                          {trace.operation || trace.serviceName || trace.traceId}
                        </span>
                        {detail && (
                          <span className="block truncate text-muted-foreground">{detail}</span>
                        )}
                      </span>
                      <span className="hidden text-muted-foreground sm:inline">
                        <DateTime compact value={trace.startTimeNs / 1e6} />
                      </span>
                      <span className="tabular-nums">
                        {trace.durationNs != null ? formatDuration(trace.durationNs / 1e6) : "—"}
                      </span>
                      <Icon.chevronRight aria-hidden className="size-3" />
                    </button>
                  </li>
                );
              })}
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
