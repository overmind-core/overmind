import { useState } from "react";

import { Link } from "@tanstack/react-router";

import { AgentInboxPanel } from "@/components/ai-components/agent-inbox-panel";
import { useInboxAgents } from "@/components/ai-components/inbox-runs";
import { AgentIdentityIcon } from "@/components/research/agent-icon";
import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import { Spinner } from "@/components/ui/spinner";
import { cn } from "@/lib/utils";

const activity: Record<string, string> = {
  blocked: "Blocked",
  failed: "Last run failed",
  queued: "Waking up",
  running: "Running now",
  waiting: "Waiting",
};

export function AgentSidebar({
  projectId,
  selected,
  selectedRun,
  onSelect,
}: {
  projectId: string;
  selected?: string;
  selectedRun?: string;
  onSelect?: () => void;
}) {
  const [directory, setDirectory] = useState(false);
  const { agents, allCards, icons } = useInboxAgents(projectId);
  if (!directory)
    return (
      <AgentInboxPanel
        icons={icons}
        onAgents={() => setDirectory(true)}
        onSelect={onSelect}
        projectId={projectId}
        selectedRun={selectedRun}
      />
    );
  return (
    <nav aria-label="Project agents" className="flex h-full min-h-0 flex-col">
      <div
        className={cn(
          "workspace-bar flex shrink-0 items-center justify-between px-3",
          onSelect && "pr-12"
        )}
      >
        <Button
          aria-label="Back to inbox"
          onClick={() => setDirectory(false)}
          size="icon-sm"
          title="Back to inbox"
          variant="ghost"
        >
          <Icon.chevronLeft />
        </Button>
        <h2 className="flex flex-1 items-center gap-2 text-sm font-medium">
          Agents
          {agents.data && (
            <span className="text-xs tabular-nums text-muted-foreground">
              {agents.data.pages[0]?.count}
            </span>
          )}
        </h2>
        <Button asChild size="icon-sm" variant="ghost">
          <Link
            aria-label="Create agent"
            onClick={onSelect}
            search={{ projectId }}
            title="Create agent"
            to="/bots/new"
          >
            <Icon.add />
          </Link>
        </Button>
      </div>
      <div className="min-h-0 flex-1 space-y-1 overflow-y-auto overscroll-contain px-1 pt-1.5 pb-2">
        {agents.isPending && <Spinner aria-label="Loading agents" className="mx-auto my-4" />}
        {agents.isSuccess && allCards.length === 0 && (
          <p className="p-2 text-sm text-muted-foreground">No agents</p>
        )}
        {allCards.map((agent) => {
          const state = agent.activityState ?? "";
          const busy = state === "running" || state === "queued";
          const detail = activity[state] ?? (agent.enabled ? agent.goal : "Paused");
          return (
            <Link
              aria-current={selected === agent.id ? "page" : undefined}
              aria-label={`${agent.name}, ${detail}`}
              className={cn(
                "flex min-w-0 items-center gap-2.5 rounded-md px-2 py-2 transition-colors hover:bg-wash-subtle focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring",
                selected === agent.id && "bg-wash-raised"
              )}
              key={agent.id}
              onClick={onSelect}
              search={{ bot: agent.id, projectId }}
              title={`${agent.name} · ${detail}`}
              to="/bots"
            >
              <span className="flex size-8 shrink-0 items-center justify-center rounded-md bg-wash-raised">
                <AgentIdentityIcon className="size-5" name={agent.icon} />
              </span>
              <span className="min-w-0 flex-1">
                <span className="block truncate text-sm font-medium">{agent.name}</span>
                <span
                  className={cn(
                    "block truncate text-xs text-muted-foreground",
                    busy && "text-info"
                  )}
                >
                  {detail}
                </span>
              </span>
              {busy ? (
                <Spinner className="shrink-0 text-info" size="sm" />
              ) : (
                (state === "blocked" || state === "failed" || state === "waiting") && (
                  <span
                    aria-hidden
                    className={cn(
                      "size-1.5 shrink-0 rounded-sm",
                      state === "waiting" ? "bg-info" : "bg-warning"
                    )}
                  />
                )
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
            More agents
          </Button>
        )}
      </div>
    </nav>
  );
}
