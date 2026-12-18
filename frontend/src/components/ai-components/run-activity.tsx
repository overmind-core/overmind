import { type ReactNode, useState } from "react";

import { Link } from "@tanstack/react-router";

import { AgentIdentityIcon } from "@/components/research/agent-icon";
import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import { Spinner } from "@/components/ui/spinner";
import { familyOf } from "@/components/workspace/agent-task-activity";
import { useAgentExecution } from "@/hooks/use-live-detail";
import type { ActivityParticipant } from "@/openapi";
import { AgentActivityThread } from "./agent-activity-thread";
import { StatusSquare } from "./agent-run-tree";
import { STATE_WORD } from "./inbox-runs";
import { ResearchReport } from "./research-report";

export function Participants({ members }: { members: ActivityParticipant[] }) {
  const agents = [...new Map(members.map((member) => [member.name, member])).values()];
  return (
    <span
      className="flex shrink-0 -space-x-1.5"
      title={agents.map((agent) => agent.name).join(", ")}
    >
      {agents.slice(0, 4).map((agent) => (
        <span
          className="flex size-7 items-center justify-center overflow-hidden rounded-sm border border-card bg-control"
          key={agent.name}
        >
          {agent.icon ? (
            <AgentIdentityIcon className="size-4" name={agent.icon} />
          ) : (
            <Icon.overmind className="size-4 text-warning" />
          )}
        </span>
      ))}
    </span>
  );
}

function RunEvidence({ projectId, run }: { projectId: string; run: string }) {
  const detail = useAgentExecution(projectId, run ?? undefined);
  if (!detail.data)
    return detail.isError ? (
      <Button onClick={() => void detail.refetch()} size="xs" variant="secondary">
        Retry activity
      </Button>
    ) : (
      <Spinner aria-label="Loading activity" />
    );
  const tasks = familyOf([detail.data]);
  return (
    <>
      <ResearchReport root={detail.data} tasks={tasks} />
      <AgentActivityThread root={detail.data} tasks={tasks} />
    </>
  );
}

export function RunActivityRow({
  projectId,
  run,
  state,
  participants,
  title,
  context,
  summary,
  children,
}: {
  projectId: string;
  run: string;
  state: string;
  participants: ActivityParticipant[];
  title: string;
  context: string;
  summary?: string;
  children?: ReactNode;
}) {
  const [open, setOpen] = useState(false);
  const failed = participants.filter((member) => member.state === "failed").length;
  const actions = participants.reduce((sum, item) => sum + item.actions, 0);
  return (
    <div className="min-w-0">
      <button
        aria-expanded={open}
        className="flex w-full min-w-0 items-center gap-3 rounded-md p-2 text-left transition-colors hover:bg-wash-subtle focus-visible:ring-2 focus-visible:ring-ring"
        onClick={() => setOpen(!open)}
        type="button"
      >
        <Participants members={participants} />
        <span className="min-w-0 flex-1 space-y-1">
          <span className="block truncate text-sm">{title}</span>
          <span className="block truncate text-xs text-muted-foreground">
            {context} · {actions} successful {actions === 1 ? "action" : "actions"}
          </span>
          {!open && summary && (
            <span className="block truncate text-xs text-muted-foreground">
              {summary.replace(/[*#`]/g, "")}
            </span>
          )}
        </span>
        <span className="flex shrink-0 flex-col items-end gap-1 text-xs text-muted-foreground">
          <span className="flex items-center gap-1.5">
            <StatusSquare size="sm" state={state} />
            {STATE_WORD[state] ?? state}
          </span>
          {failed > 0 && state !== "failed" && (
            <span className="text-destructive">
              {failed} {failed === 1 ? "task" : "tasks"} failed
            </span>
          )}
        </span>
        {open ? (
          <Icon.chevronDown className="size-3.5" />
        ) : (
          <Icon.chevronRight className="size-3.5" />
        )}
      </button>
      {open && (
        <div className="min-w-0 space-y-3 px-2 py-3 motion-safe:animate-in motion-safe:fade-in">
          <div className="flex flex-wrap gap-2">
            {participants.map((member, index) => (
              <span className="flex items-center gap-1.5 text-xs" key={member.name + index}>
                <StatusSquare size="sm" state={member.state} />
                {member.name}
                <span className="text-muted-foreground">
                  {member.actions} successful {member.actions === 1 ? "action" : "actions"}
                </span>
              </span>
            ))}
          </div>
          <div className="flex flex-wrap gap-2">
            <Button asChild size="xs" variant="secondary">
              <Link search={{ projectId, run }} to="/bots">
                Open run <Icon.forward />
              </Link>
            </Button>
            {children}
          </div>
          <RunEvidence projectId={projectId} run={run} />
        </div>
      )}
    </div>
  );
}
