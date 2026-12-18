import { useState } from "react";

import { useQuery } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";

import api from "@/client";
import { isTaskActive, StatusSquare } from "@/components/ai-components/agent-run-tree";
import { STATE_WORD } from "@/components/ai-components/inbox-runs";
import { Participants, RunActivityRow } from "@/components/ai-components/run-activity";
import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import type { ReportingSearch } from "@/lib/schemas";
import type { SignalInvestigation } from "@/openapi";

export const DAY = 86_400_000;
type Scope = { project: string; service?: string; signal?: string; since: number; until: number };
export function useInvestigations(scope: Scope, page = 1) {
  const params = { ...scope, page };
  return useQuery({
    enabled: !!scope.project,
    queryFn: ({ signal }) => api.agentTasks.agentTasksInvestigationsRetrieve(params, { signal }),
    queryKey: ["signal-investigations", params],
    refetchInterval: (q) =>
      q.state.data?.items.some((item) => isTaskActive(item.state)) ? 5000 : 30000,
    staleTime: 4000,
  });
}
function title(item: SignalInvestigation) {
  const type = item.signal.replaceAll("_", " ");
  return [type.charAt(0).toUpperCase() + type.slice(1), item.service].filter(Boolean).join(" · ");
}
export function SignalInvestigations({
  scope,
  selection,
  day,
  onDayChange,
  open,
  onOpenChange,
}: {
  scope: Scope;
  selection: ReportingSearch;
  day?: string;
  onDayChange: (day?: string) => void;
  open: boolean;
  onOpenChange: (value: boolean) => void;
}) {
  const [page, setPage] = useState(1);
  const start = day ? Date.parse(day) : undefined;
  const report = useInvestigations(
    start ? { ...scope, since: start, until: start + DAY } : scope,
    page
  );
  const latest = report.data?.items[0];
  if (!scope.project) return null;
  return (
    <section aria-label="Signal investigations" className="min-w-0 border-t border-border/60 p-2">
      {report.isError && !report.data ? (
        <Button onClick={() => void report.refetch()} size="xs" variant="secondary">
          Retry investigations
        </Button>
      ) : (
        <button
          aria-expanded={open}
          className="flex w-full min-w-0 items-center gap-3 rounded-sm px-2 py-1.5 text-left enabled:hover:bg-wash-subtle focus-visible:ring-2 focus-visible:ring-ring"
          disabled={!latest && !open}
          onClick={() => {
            setPage(1);
            onOpenChange(!open);
          }}
          type="button"
        >
          {latest ? (
            <Participants members={latest.participants} />
          ) : (
            <Icon.agent className="size-4 text-muted-foreground" />
          )}
          <span className="min-w-0 flex-1">
            <span className="flex items-baseline gap-2 text-sm font-medium">
              <span className="inline-flex items-center gap-1.5">
                {latest && <span aria-hidden className="size-1.5 rotate-45 bg-info" />}
                Investigations
              </span>
              <span className="truncate text-xs font-normal text-muted-foreground">
                {day ? day + " · " : ""}
                {report.isPending
                  ? "Loading…"
                  : report.data?.runs
                    ? report.data.runs + " linked " + (report.data.runs === 1 ? "run" : "runs")
                    : "No linked runs"}
              </span>
            </span>
            {latest && !open && (
              <span className="block truncate text-xs text-muted-foreground">
                {latest.source === "webhook" && "Webhook · "}
                {title(latest)} ·{" "}
                {latest.participants
                  .map((p) => p.name)
                  .filter((v, i, a) => a.indexOf(v) === i)
                  .join(", ")}{" "}
                {latest.summary && ` · ${latest.summary}`}
              </span>
            )}
          </span>
          {latest && !open && (
            <span className="flex items-center gap-1.5 text-xs text-muted-foreground">
              <StatusSquare size="sm" state={latest.state} />
              {STATE_WORD[latest.state] ?? latest.state}
            </span>
          )}
          {(latest || open) &&
            (open ? (
              <Icon.chevronDown className="size-4" />
            ) : (
              <Icon.chevronRight className="size-4" />
            ))}
        </button>
      )}
      {open && (
        <div
          className="mt-1 max-h-[50vh] overflow-auto overscroll-contain motion-safe:animate-in motion-safe:fade-in"
          key={page}
        >
          {day && (
            <Button onClick={() => onDayChange()} size="xs" variant="secondary">
              All days
            </Button>
          )}
          {report.data?.items.map((item) => (
            <RunActivityRow
              context={[
                item.source === "webhook" ? "Webhook signal" : "Signal",
                new Date(item.occurred).toLocaleString("en-GB", {
                  day: "numeric",
                  hour: "2-digit",
                  minute: "2-digit",
                  month: "short",
                  timeZone: "UTC",
                }) + " UTC",
              ].join(" · ")}
              key={item.id}
              participants={item.participants}
              projectId={scope.project}
              run={item.run}
              state={item.state}
              summary={item.summary}
              title={title(item)}
            >
              {item.trace && /^[a-f0-9]{32}$/i.test(item.trace) && (
                <Button asChild size="xs" variant="secondary">
                  <Link
                    params={{ traceId: item.trace }}
                    search={{ projectId: scope.project, reportingReturn: selection }}
                    to="/observability/$traceId"
                  >
                    View trace
                  </Link>
                </Button>
              )}
              {item.source === "signal" && item.signalId && (
                <Button asChild size="xs" variant="secondary">
                  <Link
                    onClick={() => {
                      setPage(1);
                      onOpenChange(false);
                    }}
                    search={{
                      ...selection,
                      call: undefined,
                      event: item.signalId,
                      projectId: scope.project,
                      view: "signals",
                    }}
                    to="/telemetry/reporting"
                  >
                    View signal
                  </Link>
                </Button>
              )}
            </RunActivityRow>
          ))}
          {(page > 1 || report.data?.more) && (
            <div className="flex items-center justify-between p-2">
              <Button
                disabled={page === 1}
                onClick={() => setPage(page - 1)}
                size="xs"
                variant="secondary"
              >
                Newer
              </Button>
              <Button
                disabled={!report.data?.more}
                onClick={() => setPage(page + 1)}
                size="xs"
                variant="secondary"
              >
                Older
              </Button>
            </div>
          )}
        </div>
      )}
    </section>
  );
}
