import { useEffect, useMemo, useState } from "react";

import { useQuery } from "@tanstack/react-query";
import { Link, useNavigate, useRouterState } from "@tanstack/react-router";

import api from "@/client";
import { StatusSquare } from "@/components/ai-components/agent-run-tree";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import { ListToolbar } from "@/components/ui/list-toolbar";
import { SearchInput } from "@/components/ui/search-input";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { LoadingState } from "@/components/ui/spinner";
import { useDebouncedValue } from "@/hooks/use-debounced-value";
import { formatCost, formatDuration } from "@/lib/formatters";
import { errorMessage } from "@/lib/notify";
import { cn } from "@/lib/utils";
import type { AgentExecution } from "@/openapi";

type InboxView = "all" | "attention" | "running" | "completed";

const STATE_WORD: Record<string, string> = {
  blocked: "Blocked",
  cancelled: "Cancelled",
  failed: "Failed",
  queued: "Queued",
  running: "Running",
  succeeded: "Done",
  waiting: "Waiting",
};

function isAttention(state: string): boolean {
  return state === "blocked" || state === "failed";
}

function isRunning(state: string): boolean {
  return state === "running" || state === "queued" || state === "waiting";
}

function formatRelative(date: Date, now: number): string {
  const diff = Math.max(0, now - date.getTime());
  if (diff < 60_000) return "now";
  if (diff < 3_600_000) return `${Math.floor(diff / 60_000)}m`;
  if (diff < 86_400_000) return `${Math.floor(diff / 3_600_000)}h`;
  const days = Math.floor(diff / 86_400_000);
  if (days === 1) return "1d";
  if (days < 7) return `${days}d`;
  return date.toLocaleDateString("en-GB", { day: "numeric", month: "short" });
}

function shortHeadline(raw: string, maxLen = 110): string {
  const clean = raw
    .replace(/\b(?:cell|job|run|action|task):[0-9a-f-]{8,}\b/gi, "")
    .replace(/\s+/g, " ")
    .trim();
  if (!clean) return "Agent run";
  const match = clearSentence(clean);
  return match.length <= maxLen ? match : `${match.slice(0, maxLen - 1).trimEnd()}…`;
}

function clearSentence(clean: string): string {
  const match = clean.match(/^(.+?[.!?])(?:\s|$)/);
  return match ? match[1] : clean;
}

function RunRow({
  run,
  selected,
  now,
  onSelect,
}: {
  run: AgentExecution;
  selected: boolean;
  now: number;
  onSelect: () => void;
}) {
  const durationMs = run.completedAt ? run.completedAt.getTime() - run.createdAt.getTime() : null;
  const costText =
    run.decisionCostUsd != null && run.decisionCostUsd > 0 ? formatCost(run.decisionCostUsd) : null;
  const metaParts = [STATE_WORD[run.state] ?? run.state];
  if (durationMs != null) metaParts.push(formatDuration(durationMs));
  if (costText) metaParts.push(costText);

  return (
    <button
      aria-current={selected ? "page" : undefined}
      className={cn(
        "group flex w-full min-w-0 cursor-pointer items-center gap-2.5 rounded-md px-2 py-2 text-left transition-colors duration-150 focus-visible:ring-2 focus-visible:ring-ring/60 focus-visible:outline-none",
        selected ? "bg-accent" : "hover:bg-wash-raised"
      )}
      data-slot="agent-runs-row"
      onClick={onSelect}
      type="button"
    >
      <StatusSquare size="sm" state={run.state} />
      <span className="min-w-0 flex-1 space-y-0.5">
        <span className="block truncate text-sm text-foreground">
          {shortHeadline(run.objective, 90)}
        </span>
        <span className="block truncate text-xs text-muted-foreground">
          {metaParts.join(" · ")}
        </span>
      </span>
      <time
        className="shrink-0 text-xs text-muted-foreground tabular-nums"
        dateTime={run.createdAt.toISOString()}
      >
        {formatRelative(run.createdAt, now)}
      </time>
      <Icon.chevronRight
        aria-hidden
        className="size-3.5 shrink-0 text-muted-foreground/70 transition-transform duration-150 group-hover:translate-x-0.5"
      />
    </button>
  );
}

function AgentRunsNavigation({
  projectId,
  agentId,
  selectedRun,
  enabled,
}: {
  projectId: string;
  agentId: string;
  selectedRun?: string;
  enabled: boolean;
}) {
  const navigate = useNavigate();
  const [view, setView] = useState<InboxView>("all");
  const [search, setSearch] = useState("");
  const debouncedSearch = useDebouncedValue(search, 250);
  const [page, setPage] = useState(1);
  const [now, setNow] = useState(Date.now);

  useEffect(() => {
    const timer = window.setInterval(() => {
      if (!document.hidden) setNow(Date.now());
    }, 30_000);
    return () => window.clearInterval(timer);
  }, []);

  const runsQuery = useQuery({
    enabled: enabled && !!agentId,
    queryFn: () =>
      api.agentTasks.agentTasksExecutionsList({
        agent: agentId,
        order: "-date",
        page,
        project: projectId,
        state: view === "completed" ? "succeeded" : undefined,
      }),
    queryKey: ["agent-executions", projectId, agentId, page, view],
    refetchInterval: 4000,
  });

  const rawRuns = runsQuery.data?.results ?? [];
  const filteredRuns = useMemo(() => {
    const needle = debouncedSearch.trim().toLowerCase();
    return rawRuns.filter((run) => {
      if (view === "attention" && !isAttention(run.state)) return false;
      if (view === "running" && !isRunning(run.state)) return false;
      if (view === "completed" && run.state !== "succeeded") return false;
      if (!needle) return true;
      return (
        run.objective.toLowerCase().includes(needle) || run.name.toLowerCase().includes(needle)
      );
    });
  }, [rawRuns, view, debouncedSearch]);

  const selectRun = (runId?: string) => {
    void navigate({
      search: { bot: agentId, projectId, run: runId },
      to: "/bots",
    });
  };

  return (
    <div className="flex min-h-0 flex-1 flex-col gap-2 overflow-hidden px-1 pt-2 pb-2">
      <ListToolbar
        className="gap-2"
        filters={
          <Select
            onValueChange={(value) => {
              setView(value as InboxView);
              setPage(1);
            }}
            value={view}
          >
            <SelectTrigger aria-label="Filter runs" size="xs">
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value="all">All</SelectItem>
              <SelectItem value="attention">Needs attention</SelectItem>
              <SelectItem value="running">Running</SelectItem>
              <SelectItem value="completed">Done</SelectItem>
            </SelectContent>
          </Select>
        }
        hasActiveFilters={!!search || view !== "all"}
        onClearFilters={() => {
          setSearch("");
          setView("all");
          setPage(1);
        }}
        primary={
          <Button asChild size="icon-xs" variant="ghost">
            <Link aria-label="All agents" search={{ projectId }} to="/bots">
              <Icon.back />
            </Link>
          </Button>
        }
        search={
          <SearchInput
            className="min-w-0 flex-1"
            label="Search runs"
            onChange={(event) => {
              setSearch(event.target.value);
              setPage(1);
            }}
            onClear={() => setSearch("")}
            placeholder="Search runs"
            size="xs"
            value={search}
          />
        }
      />

      <nav aria-label="Agent runs" className="min-h-0 flex-1 overflow-y-auto overscroll-contain">
        {runsQuery.isPending && <LoadingState label="Loading runs" />}
        {runsQuery.error && <Alert variant="destructive">{errorMessage(runsQuery.error)}</Alert>}
        {!runsQuery.isPending && filteredRuns.length === 0 && (
          <p className="px-2 py-6 text-center text-xs text-muted-foreground">
            {debouncedSearch || view !== "all" ? "No matching runs" : "No runs yet"}
          </p>
        )}
        <div className="space-y-0.5">
          {filteredRuns.map((run) => (
            <RunRow
              key={run.id}
              now={now}
              onSelect={() => selectRun(run.id)}
              run={run}
              selected={selectedRun === run.id}
            />
          ))}
        </div>
        {(page > 1 || runsQuery.data?.next) && (
          <div className="mt-2 flex items-center justify-between gap-2 px-1">
            <span className="text-xs text-muted-foreground tabular-nums">Page {page}</span>
            <div className="flex items-center gap-1">
              <Button
                disabled={page === 1}
                onClick={() => setPage((p) => Math.max(1, p - 1))}
                size="xs"
                type="button"
                variant="secondary"
              >
                Previous
              </Button>
              <Button
                disabled={!runsQuery.data?.next}
                onClick={() => setPage((p) => p + 1)}
                size="xs"
                type="button"
                variant="secondary"
              >
                Next
              </Button>
            </div>
          </div>
        )}
      </nav>
    </div>
  );
}

export function AgentRunsSidebar({ open }: { open: boolean }) {
  const projectId = useRouterState({
    select: (state) => (state.location.search as { projectId?: string }).projectId,
  });
  const bot = useRouterState({
    select: (state) => (state.location.search as { bot?: string }).bot,
  });
  const run = useRouterState({
    select: (state) => (state.location.search as { run?: string }).run,
  });

  return (
    <aside
      aria-hidden={!open}
      aria-label="Agent runs"
      className="min-h-0 min-w-0 overflow-hidden"
      data-slot="agent-runs-sidebar"
      id="agent-runs-navigation"
      inert={!open}
    >
      <div className="flex h-full w-full flex-col border-r border-sidebar-border px-2 md:w-62">
        {projectId && bot ? (
          <AgentRunsNavigation
            agentId={bot}
            enabled={open}
            key={`${projectId}:${bot}`}
            projectId={projectId}
            selectedRun={run}
          />
        ) : null}
      </div>
    </aside>
  );
}
