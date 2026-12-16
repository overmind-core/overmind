// Adapted from AI SDK Agents agent-inbox; see NOTICE.md.

import { useEffect, useMemo, useRef, useState } from "react";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, useNavigate } from "@tanstack/react-router";
import { AnimatePresence, motion, useReducedMotion } from "motion/react";

import api from "@/client";
import { AgentIdentityIcon } from "@/components/research/agent-icon";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { EmptyState } from "@/components/ui/empty-state";
import { Icon } from "@/components/ui/icons";
import { Input } from "@/components/ui/input";
import { LoadingState } from "@/components/ui/spinner";
import { Switch } from "@/components/ui/switch";
import { AgentTaskActivity } from "@/components/workspace/agent-task-activity";
import { formatCost, formatDuration } from "@/lib/formatters";
import { errorMessage } from "@/lib/notify";
import { TITLE } from "@/lib/typography";
import { cn } from "@/lib/utils";
import type {
  AgentCard,
  AgentExecution,
  AgentSubscription,
  SubscriptionCreateSourceEnum,
} from "@/openapi";
import { StatusSquare } from "./agent-run-tree";
import { DevRunCounts } from "./dev-run-counts";
import { TriggerList } from "./trigger-list";

type InboxView = "all" | "attention" | "running" | "completed";
type SortKey = "-date" | "-duration" | "-cost";
type AgentTab = "runs" | "triggers";

const EASE = [0.22, 1, 0.36, 1] as const;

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

/** Distils a potentially verbose machine prompt into one crisp headline. */
function shortHeadline(raw: string, maxLen = 110): string {
  const clean = raw
    .replace(/\b(?:cell|job|run|action|task):[0-9a-f-]{8,}\b/gi, "")
    .replace(/\s+/g, " ")
    .trim();
  if (!clean) return "Agent run";
  const match = clean.match(/^(.+?[.!?])(?:\s|$)/);
  const sentence = match ? match[1] : clean;
  return sentence.length <= maxLen ? sentence : `${sentence.slice(0, maxLen - 1).trimEnd()}…`;
}

/** Clean, floating run card row. */
function RunRow({
  run,
  agentIcon,
  showAgent,
  now,
  onSelect,
}: {
  run: AgentExecution;
  agentIcon?: string;
  showAgent: boolean;
  now: number;
  onSelect: () => void;
}) {
  const durationMs = run.completedAt ? run.completedAt.getTime() - run.createdAt.getTime() : null;
  const costText =
    run.decisionCostUsd != null && run.decisionCostUsd > 0 ? formatCost(run.decisionCostUsd) : null;
  const metaParts: string[] = [];
  if (showAgent) metaParts.push(run.name);
  metaParts.push(STATE_WORD[run.state] ?? run.state);
  if (durationMs != null) metaParts.push(formatDuration(durationMs));
  if (costText) metaParts.push(costText);

  return (
    <button
      className="group flex w-full min-w-0 cursor-pointer items-center gap-3 rounded-md px-3 py-2.5 text-left transition-colors duration-150 hover:bg-wash-subtle focus-visible:ring-2 focus-visible:ring-ring/60 focus-visible:outline-none"
      data-slot="inbox-row"
      onClick={onSelect}
      type="button"
    >
      {showAgent ? (
        <span className="inline-flex size-8 shrink-0 items-center justify-center rounded-sm border border-border/60 bg-background text-foreground">
          {agentIcon ? (
            <AgentIdentityIcon className="size-4" name={agentIcon} />
          ) : (
            <Icon.agent aria-hidden className="size-4 text-muted-foreground" />
          )}
        </span>
      ) : (
        <StatusSquare state={run.state} />
      )}

      <span className="min-w-0 flex-1 space-y-0.5">
        <span className="block truncate text-sm text-foreground">
          {shortHeadline(run.objective, 110)}
        </span>
        <span className="block truncate text-xs text-muted-foreground">
          {metaParts.join(" · ")}
        </span>
      </span>

      <span className="flex shrink-0 items-center gap-2.5">
        <time
          className="text-xs text-muted-foreground tabular-nums"
          dateTime={run.createdAt.toISOString()}
        >
          {formatRelative(run.createdAt, now)}
        </time>
        {showAgent && <StatusSquare size="sm" state={run.state} />}
        <Icon.chevronRight
          aria-hidden
          className="size-3.5 text-muted-foreground/70 transition-transform duration-150 group-hover:translate-x-0.5"
        />
      </span>
    </button>
  );
}

function AgentTriggersPanel({
  agentId,
  agentEnabled,
  projectId,
  onSelectRun,
}: {
  agentId: string;
  agentEnabled: boolean;
  projectId: string;
  onSelectRun: (runId: string) => void;
}) {
  const client = useQueryClient();
  const manualRequest = useRef({ key: crypto.randomUUID(), text: "" });
  const triggerRequest = useRef({ fingerprint: "", key: crypto.randomUUID() });

  const triggers = useQuery({
    queryFn: () =>
      api.agentSubscriptions.agentSubscriptionsList({ agent: agentId, project: projectId }),
    queryKey: ["bot-triggers", agentId],
  });

  const runManual = useMutation({
    mutationFn: async (text: string) => {
      if (manualRequest.current.text !== text) {
        manualRequest.current = { key: crypto.randomUUID(), text };
      }
      const created = await api.managedAgents.managedAgentsTasksCreate({
        agentTaskInputRequest: { requestKey: manualRequest.current.key, text },
        id: agentId,
      });
      manualRequest.current = { key: crypto.randomUUID(), text: "" };
      return created;
    },
    onSuccess: async (created) => {
      await Promise.all([
        client.invalidateQueries({ queryKey: ["agent-executions", projectId] }),
        client.invalidateQueries({ queryKey: ["agent-cards", projectId] }),
      ]);
      onSelectRun(created.id);
    },
  });

  const handleToggleTrigger = async (trigger: AgentSubscription, enabled: boolean) => {
    await api.agentSubscriptions.agentSubscriptionsConfigureCreate({
      id: trigger.id,
      subscriptionStateRequest: { enabled },
    });
    await triggers.refetch();
  };

  const handleCreateTrigger = async (input: {
    source: SubscriptionCreateSourceEnum;
    objective: string;
    everySeconds?: number;
  }) => {
    const fingerprint = JSON.stringify({ agentId, projectId, ...input });
    if (triggerRequest.current.fingerprint !== fingerprint) {
      triggerRequest.current = { fingerprint, key: crypto.randomUUID() };
    }
    await api.agentSubscriptions.agentSubscriptionsCreate({
      subscriptionCreateRequest: {
        agent: agentId,
        name: input.objective.slice(0, 80),
        objective: input.objective,
        project: projectId,
        requestKey: triggerRequest.current.key,
        source: input.source,
        ...(input.everySeconds ? { everySeconds: input.everySeconds } : {}),
      },
    });
    triggerRequest.current = { fingerprint: "", key: crypto.randomUUID() };
    await triggers.refetch();
  };

  const handleTakeOwnership = async (trigger: AgentSubscription) => {
    await api.agentSubscriptions.agentSubscriptionsTakeOwnershipCreate({
      id: trigger.id,
      subscriptionTakeoverRequest: { requestKey: crypto.randomUUID() },
    });
    await triggers.refetch();
  };

  return (
    <div className="space-y-3">
      {runManual.error && <Alert variant="destructive">{errorMessage(runManual.error)}</Alert>}
      {triggers.error && <Alert variant="destructive">{errorMessage(triggers.error)}</Alert>}
      <TriggerList
        agentEnabled={agentEnabled}
        manualRunning={runManual.isPending}
        onCreate={handleCreateTrigger}
        onRunManual={async (text) => {
          await runManual.mutateAsync(text);
        }}
        onTakeOwnership={handleTakeOwnership}
        onToggle={handleToggleTrigger}
        triggers={triggers.data?.results ?? []}
      />
    </div>
  );
}

/** Single-panel Agent Runs workspace: sidebar owns agent selection; this canvas owns runs & run detail. */
export function AgentInbox({
  projectId,
  selectedAgent,
  selectedRun,
}: {
  projectId: string;
  selectedAgent?: string;
  selectedRun?: string;
}) {
  const navigate = useNavigate();
  const client = useQueryClient();
  const reduce = useReducedMotion();
  const [view, setView] = useState<InboxView>("all");
  const [sort, setSort] = useState<SortKey>("-date");
  const [agentTab, setAgentTab] = useState<AgentTab>("runs");
  const [searchOpen, setSearchOpen] = useState(false);
  const [search, setSearch] = useState("");
  const [page, setPage] = useState(1);
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    const timer = window.setInterval(() => {
      if (!document.hidden) setNow(Date.now());
    }, 30_000);
    return () => window.clearInterval(timer);
  }, []);

  const agentsQuery = useQuery({
    queryFn: () => api.managedAgents.managedAgentsCardsList({ page: 1, project: projectId }),
    queryKey: ["agent-cards-inbox", projectId],
    refetchInterval: 5000,
  });

  const activeAgentQuery = useQuery({
    enabled: !!selectedAgent,
    queryFn: () => api.managedAgents.managedAgentsRetrieve({ id: selectedAgent! }),
    queryKey: ["managed-agent", selectedAgent],
  });

  const toggleAgent = useMutation({
    mutationFn: (enabled: boolean) =>
      api.managedAgents.managedAgentsConfigureCreate({
        agentSettingsRequest: { enabled },
        id: selectedAgent!,
      }),
    onSuccess: async () => {
      await Promise.all([
        activeAgentQuery.refetch(),
        client.invalidateQueries({ queryKey: ["agent-cards", projectId] }),
        client.invalidateQueries({ queryKey: ["agent-cards-inbox", projectId] }),
      ]);
    },
  });

  const runsQuery = useQuery({
    queryFn: () =>
      api.agentTasks.agentTasksExecutionsList({
        agent: selectedAgent,
        order: sort,
        page,
        project: projectId,
        state: view === "completed" ? "succeeded" : undefined,
      }),
    queryKey: ["agent-executions", projectId, selectedAgent, page, view, sort],
    refetchInterval: 4000,
  });

  const detailQuery = useQuery({
    enabled: !!selectedRun,
    queryFn: () => api.agentTasks.agentTasksRetrieve({ id: selectedRun! }),
    queryKey: ["agent-execution", projectId, selectedRun],
    refetchInterval: (q) =>
      q.state.data && ["failed", "cancelled", "succeeded"].includes(q.state.data.state)
        ? false
        : 2000,
  });

  const agents: AgentCard[] = agentsQuery.data?.results ?? [];
  const agentIconsByName = useMemo(
    () => Object.fromEntries(agents.map((item) => [item.name, item.icon])),
    [agents]
  );

  const rawRuns = runsQuery.data?.results ?? [];
  const filteredRuns = useMemo(() => {
    const needle = search.trim().toLowerCase();
    return rawRuns.filter((run) => {
      if (view === "attention" && !isAttention(run.state)) return false;
      if (view === "running" && !isRunning(run.state)) return false;
      if (view === "completed" && run.state !== "succeeded") return false;
      if (!needle) return true;
      return (
        run.objective.toLowerCase().includes(needle) || run.name.toLowerCase().includes(needle)
      );
    });
  }, [rawRuns, view, search]);

  const attentionRuns = useMemo(
    () => filteredRuns.filter((run) => isAttention(run.state)),
    [filteredRuns]
  );
  const otherRuns = useMemo(
    () => filteredRuns.filter((run) => !isAttention(run.state)),
    [filteredRuns]
  );

  const attentionCount = rawRuns.filter((run) => isAttention(run.state)).length;
  const runningCount = rawRuns.filter((run) => isRunning(run.state)).length;

  const selectRun = (runId?: string) => {
    void navigate({
      search: { bot: selectedAgent, projectId, run: runId },
      to: "/bots",
    });
  };

  const selectedRunMeta = selectedRun ? rawRuns.find((item) => item.id === selectedRun) : undefined;
  const detailSpend =
    typeof detailQuery.data?.result?.decision_spend_usd === "number"
      ? detailQuery.data.result.decision_spend_usd
      : selectedRunMeta?.decisionCostUsd;
  const detailDurationMs = selectedRunMeta?.completedAt
    ? selectedRunMeta.completedAt.getTime() - selectedRunMeta.createdAt.getTime()
    : null;

  const filterOptions: { id: InboxView; label: string; count?: number }[] = [
    { id: "all", label: "All" },
    { count: attentionCount || undefined, id: "attention", label: "Needs attention" },
    { count: runningCount || undefined, id: "running", label: "Running" },
    { id: "completed", label: "Done" },
  ];

  return (
    <main
      aria-label={selectedRun ? "Agent run detail" : "Agent runs"}
      className="flex min-h-0 flex-1 flex-col overflow-y-auto bg-card"
      data-slot="agent-inbox"
    >
      {import.meta.env.DEV && selectedRun ? (
        <DevRunCounts result={detailQuery.data?.result} />
      ) : null}
      <AnimatePresence initial={false} mode="wait">
        {selectedRun ? (
          <motion.div
            animate={{ opacity: 1 }}
            className="mx-auto flex w-full max-w-3xl flex-col gap-5 px-6 py-8"
            exit={{ opacity: 0 }}
            initial={{ opacity: reduce ? 1 : 0 }}
            key={`run:${selectedRun}`}
            transition={{ duration: reduce ? 0 : 0.14, ease: EASE }}
          >
            {detailQuery.isPending && <LoadingState label="Loading run" />}
            {detailQuery.error && (
              <Alert variant="destructive">{errorMessage(detailQuery.error)}</Alert>
            )}
            {detailQuery.data && (
              <AgentTaskActivity
                costUsd={detailSpend}
                durationMs={detailDurationMs}
                onUpdate={() => detailQuery.refetch()}
                tasks={[detailQuery.data]}
              />
            )}
          </motion.div>
        ) : selectedAgent ? (
          <motion.div
            animate={{ opacity: 1 }}
            className="mx-auto flex w-full max-w-3xl flex-col gap-5 px-6 py-8"
            exit={{ opacity: 0 }}
            initial={{ opacity: reduce ? 1 : 0 }}
            key={`agent:${selectedAgent}`}
            transition={{ duration: reduce ? 0 : 0.14, ease: EASE }}
          >
            {activeAgentQuery.data && (
              <div className="flex items-center justify-end gap-3">
                <div className="flex items-center gap-1 rounded-sm border border-border/60 bg-background p-0.5">
                  <button
                    aria-pressed={agentTab === "runs"}
                    className={cn(
                      "cursor-pointer rounded-xs border-0 px-2.5 py-1 text-xs transition-colors duration-150 focus-visible:ring-2 focus-visible:ring-ring/60 focus-visible:outline-none",
                      agentTab === "runs"
                        ? "bg-wash-raised text-foreground"
                        : "bg-transparent text-muted-foreground hover:text-foreground"
                    )}
                    onClick={() => setAgentTab("runs")}
                    type="button"
                  >
                    Runs
                  </button>
                  <button
                    aria-pressed={agentTab === "triggers"}
                    className={cn(
                      "cursor-pointer rounded-xs border-0 px-2.5 py-1 text-xs transition-colors duration-150 focus-visible:ring-2 focus-visible:ring-ring/60 focus-visible:outline-none",
                      agentTab === "triggers"
                        ? "bg-wash-raised text-foreground"
                        : "bg-transparent text-muted-foreground hover:text-foreground"
                    )}
                    onClick={() => setAgentTab("triggers")}
                    type="button"
                  >
                    Triggers
                  </button>
                </div>
                <div className="flex items-center gap-2">
                  <span className="text-xs text-muted-foreground">
                    {activeAgentQuery.data.enabled ? "On" : "Off"}
                  </span>
                  <Switch
                    aria-label={
                      activeAgentQuery.data.enabled
                        ? `Pause ${activeAgentQuery.data.name}`
                        : `Enable ${activeAgentQuery.data.name}`
                    }
                    checked={activeAgentQuery.data.enabled}
                    disabled={toggleAgent.isPending}
                    onCheckedChange={(checked) => toggleAgent.mutate(checked)}
                    size="sm"
                  />
                </div>
              </div>
            )}

            {toggleAgent.error && (
              <Alert variant="destructive">{errorMessage(toggleAgent.error)}</Alert>
            )}

            {agentTab === "triggers" && activeAgentQuery.data ? (
              <AgentTriggersPanel
                agentEnabled={activeAgentQuery.data.enabled}
                agentId={selectedAgent}
                onSelectRun={(id) => selectRun(id)}
                projectId={projectId}
              />
            ) : null}
          </motion.div>
        ) : (
          <motion.div
            animate={{ opacity: 1 }}
            className="mx-auto flex w-full max-w-3xl flex-col gap-5 px-6 py-8"
            exit={{ opacity: 0 }}
            initial={{ opacity: reduce ? 1 : 0 }}
            key="list:all"
            transition={{ duration: reduce ? 0 : 0.14, ease: EASE }}
          >
            <header className="flex flex-wrap items-start justify-between gap-4">
              <div className="space-y-0.5">
                <h1 className={cn(TITLE.section, "text-foreground")}>Agent runs</h1>
                <p className="m-0 text-xs text-muted-foreground">
                  {attentionCount > 0
                    ? `${attentionCount} ${attentionCount === 1 ? "run needs" : "runs need"} attention`
                    : "All recent runs across your project"}
                  {runningCount > 0 ? ` · ${runningCount} running` : ""}
                </p>
              </div>
              <Button asChild size="xs" variant="secondary">
                <Link search={{ projectId }} to="/bots/new">
                  <Icon.add aria-hidden />
                  Create agent
                </Link>
              </Button>
            </header>

            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex flex-wrap items-center gap-1">
                {filterOptions.map((item) => {
                  const active = view === item.id;
                  return (
                    <button
                      aria-pressed={active}
                      className={cn(
                        "inline-flex h-7 cursor-pointer items-center gap-1.5 rounded-sm border-0 px-2.5 text-xs transition-colors duration-150 focus-visible:ring-2 focus-visible:ring-ring/60 focus-visible:outline-none",
                        active
                          ? "bg-wash-raised text-foreground"
                          : "bg-transparent text-muted-foreground hover:bg-wash-subtle hover:text-foreground"
                      )}
                      key={item.id}
                      onClick={() => {
                        setView(item.id);
                        setPage(1);
                      }}
                      type="button"
                    >
                      <span>{item.label}</span>
                      {item.count != null && item.count > 0 && (
                        <span
                          className={cn(
                            "tabular-nums",
                            item.id === "attention" ? "text-warning" : "text-info"
                          )}
                        >
                          {item.count}
                        </span>
                      )}
                    </button>
                  );
                })}
              </div>

              <div className="flex items-center gap-1.5">
                {searchOpen && (
                  <Input
                    aria-label="Filter runs"
                    autoFocus
                    className="w-44"
                    onChange={(event) => setSearch(event.target.value)}
                    placeholder="Filter…"
                    size="xs"
                    value={search}
                  />
                )}
                <Button
                  aria-label={searchOpen ? "Close search" : "Search runs"}
                  onClick={() => {
                    if (searchOpen) setSearch("");
                    setSearchOpen((v) => !v);
                  }}
                  size="icon-xs"
                  type="button"
                  variant="ghost"
                >
                  {searchOpen ? <Icon.close /> : <Icon.search />}
                </Button>
                <Button
                  aria-label="Change sort order"
                  onClick={() =>
                    setSort((current) =>
                      current === "-date"
                        ? "-duration"
                        : current === "-duration"
                          ? "-cost"
                          : "-date"
                    )
                  }
                  size="xs"
                  type="button"
                  variant="secondary"
                >
                  {sort === "-date" ? "Newest" : sort === "-duration" ? "Duration" : "Cost"}
                </Button>
              </div>
            </div>

            {runsQuery.isPending && <LoadingState label="Loading runs" />}
            {runsQuery.error && (
              <Alert variant="destructive">{errorMessage(runsQuery.error)}</Alert>
            )}

            {!runsQuery.isPending && filteredRuns.length === 0 && (
              <EmptyState
                description={
                  search
                    ? "Try a different filter."
                    : "Runs from chat, triggers, and direct tasks will show up here."
                }
                icon={Icon.agent}
                title={search ? "No matching runs" : "No runs yet"}
              />
            )}

            {attentionRuns.length > 0 && (
              <section aria-label="Needs attention" className="space-y-1">
                <div className="flex items-center justify-between px-3 text-xs text-muted-foreground">
                  <span>Needs attention</span>
                  <span className="tabular-nums text-warning">{attentionRuns.length}</span>
                </div>
                <div className="space-y-0.5">
                  {attentionRuns.map((run) => (
                    <RunRow
                      agentIcon={agentIconsByName[run.name]}
                      key={run.id}
                      now={now}
                      onSelect={() => selectRun(run.id)}
                      run={run}
                      showAgent
                    />
                  ))}
                </div>
              </section>
            )}

            {otherRuns.length > 0 && (
              <section aria-label="Other runs" className="space-y-1">
                {attentionRuns.length > 0 && (
                  <div className="px-3 text-xs text-muted-foreground">Everything else</div>
                )}
                <div className="space-y-0.5">
                  {otherRuns.map((run) => (
                    <RunRow
                      agentIcon={agentIconsByName[run.name]}
                      key={run.id}
                      now={now}
                      onSelect={() => selectRun(run.id)}
                      run={run}
                      showAgent
                    />
                  ))}
                </div>
              </section>
            )}

            {(page > 1 || runsQuery.data?.next) && (
              <div className="flex items-center justify-between gap-2 pt-2">
                <span className="text-xs text-muted-foreground tabular-nums">Page {page}</span>
                <div className="flex items-center gap-1.5">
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
          </motion.div>
        )}
      </AnimatePresence>
    </main>
  );
}
