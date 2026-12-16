import { useState } from "react";

import { useQuery } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";

import api from "@/client";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { EmptyState } from "@/components/ui/empty-state";
import { Icon } from "@/components/ui/icons";
import { SortableHeader, type SortState } from "@/components/ui/sortable-header";
import { LoadingState } from "@/components/ui/spinner";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { formatCost, formatDuration } from "@/lib/formatters";
import { errorMessage } from "@/lib/notify";
import { cn } from "@/lib/utils";
import { AgentTaskActivity } from "./agent-task-activity";

type Column = "cost" | "date" | "duration";

export function AgentExecutions({ projectId, agent }: { projectId: string; agent?: string }) {
  const [page, setPage] = useState(1);
  const [failed, setFailed] = useState(false);
  const [selected, select] = useState<string>();
  const [sort, setSort] = useState<SortState<Column>>({ dir: "desc", key: "date" });
  const runs = useQuery({
    queryFn: () =>
      api.agentTasks.agentTasksExecutionsList({
        agent,
        order: sort.dir === "desc" ? `-${sort.key}` : sort.key,
        page,
        project: projectId,
        state: failed ? "failed" : undefined,
      }),
    queryKey: ["agent-executions", projectId, agent, page, failed, sort],
    refetchInterval: 4000,
  });
  const detail = useQuery({
    enabled: !!selected,
    queryFn: () => api.agentTasks.agentTasksRetrieve({ id: selected! }),
    queryKey: ["agent-execution", projectId, selected],
    refetchInterval: (q) =>
      q.state.data && ["failed", "cancelled", "succeeded"].includes(q.state.data.state)
        ? false
        : 2000,
  });
  const onSort = (key: Column) => {
    setPage(1);
    select(undefined);
    setSort({ dir: sort.key === key && sort.dir === "desc" ? "asc" : "desc", key });
  };
  const changeFilter = (value: boolean) => {
    setPage(1);
    setFailed(value);
    select(undefined);
  };
  return (
    <section aria-label="Agent executions" className="min-w-0 space-y-3">
      <div className="flex items-center gap-1 border-b border-border pb-3">
        {(["All runs", "Failed"] as const).map((label, index) => (
          <Button
            aria-pressed={failed === !!index}
            key={label}
            onClick={() => changeFilter(!!index)}
            size="sm"
            variant={failed === !!index ? "secondary" : "ghost"}
          >
            {label}
          </Button>
        ))}
        {runs.data && (
          <span className="ml-auto text-xs text-muted-foreground">
            {runs.data.count} {runs.data.count === 1 ? "run" : "runs"}
          </span>
        )}
      </div>
      {runs.error && <Alert variant="destructive">{errorMessage(runs.error)}</Alert>}
      {runs.isPending && <LoadingState label="Loading runs" />}
      <div
        className={cn("grid gap-4", selected && "lg:grid-cols-[minmax(0,3fr)_minmax(18rem,2fr)]")}
      >
        <div className="min-w-0 space-y-3">
          {runs.data &&
            (runs.data.count === 0 ? (
              <EmptyState icon={Icon.agent} title={failed ? "No failed runs" : "No runs yet"} />
            ) : (
              <Table>
                <TableHeader>
                  <TableRow>
                    <TableHead>Run</TableHead>
                    <SortableHeader
                      label="Duration"
                      onSort={onSort}
                      sort={sort}
                      sortKey="duration"
                    />
                    <SortableHeader label="Cost" onSort={onSort} sort={sort} sortKey="cost">
                      <abbr
                        className="no-underline"
                        title="Reported cost of this agent’s decision calls"
                      >
                        Cost
                      </abbr>
                    </SortableHeader>
                    <SortableHeader label="Date" onSort={onSort} sort={sort} sortKey="date" />
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {runs.data.results.map((run) => (
                    <TableRow
                      data-state={run.id === selected ? "selected" : undefined}
                      key={run.id}
                    >
                      <TableCell className="max-w-80">
                        <button
                          aria-expanded={selected === run.id}
                          className="block w-full truncate rounded-sm text-left hover:underline focus-visible:ring-2 focus-visible:ring-ring"
                          onClick={() => select(selected === run.id ? undefined : run.id)}
                          type="button"
                        >
                          {run.objective}
                        </button>
                        <span className="text-xs text-muted-foreground">
                          {run.name} · {run.state}
                        </span>
                      </TableCell>
                      <TableCell>
                        {formatDuration(
                          run.completedAt
                            ? run.completedAt.getTime() - run.createdAt.getTime()
                            : null
                        )}
                      </TableCell>
                      <TableCell>
                        {run.decisionCostUsd === 0 ? "$0.00" : formatCost(run.decisionCostUsd)}
                      </TableCell>
                      <TableCell>
                        <time dateTime={run.createdAt.toISOString()}>
                          {run.createdAt.toLocaleString(undefined, {
                            dateStyle: "medium",
                            timeStyle: "short",
                          })}
                        </time>
                      </TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            ))}
          {(page > 1 || runs.data?.next) && (
            <div className="flex justify-end gap-2">
              <Button
                disabled={page === 1}
                onClick={() => {
                  setPage(page - 1);
                  select(undefined);
                }}
                size="sm"
                variant="secondary"
              >
                Previous
              </Button>
              <Button
                disabled={!runs.data?.next}
                onClick={() => {
                  setPage(page + 1);
                  select(undefined);
                }}
                size="sm"
                variant="secondary"
              >
                Next
              </Button>
            </div>
          )}
        </div>
        {selected && (
          <section
            aria-label="Selected run"
            className="order-first min-w-0 space-y-3 self-start rounded-md border border-border bg-card p-3 lg:sticky lg:top-0 lg:order-last lg:max-h-[76vh] lg:overflow-auto"
          >
            <div className="flex items-center justify-between gap-3">
              <h2 className="truncate text-sm">{detail.data?.objective ?? "Run details"}</h2>
              <Button
                aria-label="Close run"
                onClick={() => select(undefined)}
                size="icon-xs"
                variant="ghost"
              >
                <Icon.close />
              </Button>
            </div>
            {detail.data?.traceId && (
              <Link
                className="text-xs underline"
                params={{ traceId: detail.data.traceId }}
                search={{ projectId }}
                to="/observability/$traceId"
              >
                View trace
              </Link>
            )}
            {detail.isPending && <LoadingState label="Loading run" />}
            {detail.error && <Alert variant="destructive">{errorMessage(detail.error)}</Alert>}
            {detail.data && (
              <AgentTaskActivity onUpdate={() => detail.refetch()} tasks={[detail.data]} />
            )}
          </section>
        )}
      </div>
    </section>
  );
}
