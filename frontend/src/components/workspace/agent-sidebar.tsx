import { useInfiniteQuery } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";

import api from "@/client";
import { AgentIdentityIcon } from "@/components/research/agent-icon";
import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import { Spinner } from "@/components/ui/spinner";
import { cn } from "@/lib/utils";
import type { PaginatedAgentCardList } from "@/openapi";

const activity: Record<string, string> = {
  blocked: "Blocked",
  failed: "Last run failed",
  queued: "Waking up",
  running: "Running now",
  waiting: "Waiting",
};

export function AgentSidebar({
  projectId,
  compact,
  selected,
  onSelect,
}: {
  projectId: string;
  compact: boolean;
  selected?: string;
  onSelect: () => void;
}) {
  const agents = useInfiniteQuery({
    getNextPageParam: (last: PaginatedAgentCardList, pages) =>
      last.next ? pages.length + 1 : undefined,
    initialPageParam: 1,
    queryFn: ({ pageParam }) =>
      api.managedAgents.managedAgentsCardsList({ page: pageParam, project: projectId }),
    queryKey: ["agent-cards", projectId],
    refetchInterval: 4000,
  });
  const cards = new Map(
    agents.data?.pages.flatMap((page) => page.results.map((agent) => [agent.id, agent] as const))
  );
  const allCards = Array.from(cards.values());
  const attentionCount = allCards.filter((agent) =>
    ["blocked", "failed"].includes(agent.activityState ?? "")
  ).length;
  const runningCount = allCards.filter((agent) =>
    ["running", "queued"].includes(agent.activityState ?? "")
  ).length;
  return (
    <nav aria-label="Project agents" className="mt-4 border-t border-border/70 pt-2">
      <div
        className={cn("flex items-center justify-between px-2", compact && "justify-center px-0")}
      >
        {!compact && (
          <Link
            className="flex items-center gap-1.5 text-xs text-muted-foreground hover:text-foreground"
            onClick={onSelect}
            search={{ projectId }}
            to="/bots"
          >
            <span>Agents</span>
            {attentionCount > 0 ? (
              <span className="rounded-xs bg-warning/10 px-1.5 py-0.5 text-xs text-warning">
                {attentionCount}
              </span>
            ) : runningCount > 0 ? (
              <span className="rounded-xs bg-info/10 px-1.5 py-0.5 text-xs text-info">
                {runningCount}
              </span>
            ) : null}
          </Link>
        )}
        <Button asChild size="icon-xs" variant="ghost">
          <Link aria-label="Create agent" onClick={onSelect} search={{ projectId }} to="/bots/new">
            <Icon.add />
          </Link>
        </Button>
      </div>
      {Array.from(cards.values(), (agent) => {
        const state = agent.activityState ?? "";
        const busy = state === "running" || state === "queued";
        const detail = activity[state] ?? (agent.enabled ? agent.goal : "Paused");
        return (
          <Link
            aria-current={selected === agent.id ? "page" : undefined}
            aria-label={`${agent.name}, ${detail}`}
            className={cn(
              "mt-1 flex min-w-0 items-center gap-2 rounded-md px-2 py-2 hover:bg-wash-raised focus-visible:ring-2 focus-visible:ring-ring",
              selected === agent.id && "bg-accent",
              compact && "justify-center px-0"
            )}
            key={agent.id}
            onClick={onSelect}
            search={{ bot: agent.id, projectId }}
            to="/bots"
          >
            <span className="relative flex size-7 shrink-0 items-center justify-center rounded-md border border-border bg-card">
              <AgentIdentityIcon className="size-4" name={agent.icon} />
              {busy && (
                <span className="absolute -right-1 -bottom-1 rounded-sm bg-card text-info">
                  <Spinner size="sm" />
                </span>
              )}
            </span>
            {!compact && (
              <span className="min-w-0">
                <span className="block truncate text-sm">{agent.name}</span>
                <span
                  className={cn(
                    "block truncate text-xs text-muted-foreground",
                    busy && "text-info",
                    ["failed", "blocked"].includes(state) && "text-warning"
                  )}
                >
                  {detail}
                </span>
              </span>
            )}
          </Link>
        );
      })}
      {agents.isError && (
        <Button onClick={() => void agents.refetch()} size="xs" variant="secondary">
          Retry agents
        </Button>
      )}
      {agents.hasNextPage && (
        <Button
          aria-label="More agents"
          disabled={agents.isFetchingNextPage}
          onClick={() => void agents.fetchNextPage()}
          size="xs"
          variant="secondary"
        >
          {compact ? "…" : "More agents"}
        </Button>
      )}
    </nav>
  );
}
