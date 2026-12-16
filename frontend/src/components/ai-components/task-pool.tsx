// Adapted from AI SDK Agents task-pool; see NOTICE.md.

import { useId, useState } from "react";

import { AgentIdentityIcon } from "@/components/research/agent-icon";
import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import { Spinner } from "@/components/ui/spinner";
import { cn } from "@/lib/utils";
import type { AgentTaskDetail } from "@/openapi";

import { StatusSquare } from "./agent-run-tree";

function conciseReason(task: AgentTaskDetail): string | null {
  const result = task.result;
  if (!result || typeof result !== "object") return null;
  const raw =
    typeof result.summary === "string" && result.summary.trim()
      ? result.summary
      : typeof result.reason === "string" && result.reason.trim()
        ? result.reason.replaceAll("_", " ")
        : "";
  if (!raw) return null;
  const clean = raw.replace(/\s+/g, " ").trim();
  const match = clean.match(/^(.+?[.!?])(?:\s|$)/);
  const sentence = match ? match[1] : clean;
  return sentence.length > 130 ? `${sentence.slice(0, 129).trimEnd()}…` : sentence;
}

function TaskRow({
  task,
  iconName,
  onSelect,
  onRecover,
  recovering,
}: {
  task: AgentTaskDetail;
  iconName?: string;
  onSelect?: (task: AgentTaskDetail) => void;
  onRecover?: (task: AgentTaskDetail) => void;
  recovering: boolean;
}) {
  const isBlocked = task.state === "blocked";
  const isAttention = isBlocked || task.state === "failed";
  const note = isAttention ? conciseReason(task) : null;

  return (
    <div
      className="group flex min-w-0 items-center gap-2.5 rounded-sm px-2.5 py-2 transition-colors duration-150 hover:bg-wash-raised"
      data-slot="task-pool-row"
      data-state={task.state}
    >
      <StatusSquare size="sm" state={task.state} />

      <button
        className={cn(
          "min-w-0 flex-1 rounded-xs border-0 bg-transparent p-0 text-left focus-visible:ring-2 focus-visible:ring-ring/60 focus-visible:outline-none",
          onSelect ? "cursor-pointer" : "cursor-default"
        )}
        disabled={!onSelect}
        onClick={() => onSelect?.(task)}
        type="button"
      >
        <span className="block truncate text-xs text-foreground">{task.objective}</span>
        {note && (
          <span className="mt-0.5 block truncate text-xs text-muted-foreground">{note}</span>
        )}
      </button>

      <div className="flex shrink-0 items-center gap-2">
        {iconName && (
          <span className="hidden items-center gap-1 text-xs text-muted-foreground sm:inline-flex">
            <AgentIdentityIcon className="size-3.5" name={iconName} />
            <span className="max-w-28 truncate">{task.name}</span>
          </span>
        )}
        {isBlocked && onRecover && (
          <Button
            disabled={recovering}
            onClick={() => onRecover(task)}
            size="xs"
            type="button"
            variant="secondary"
          >
            {recovering ? <Spinner size="sm" /> : <Icon.refresh aria-hidden />}
            Recover
          </Button>
        )}
        {onSelect && (
          <Icon.chevronRight
            aria-hidden
            className="size-3.5 text-muted-foreground transition-transform duration-150 group-hover:translate-x-0.5"
          />
        )}
      </div>
    </div>
  );
}

export function TaskPool({
  tasks,
  title = "Tasks",
  agentIcons,
  onRecover,
  recoveringId,
  onSelectTask,
  className,
}: {
  tasks: AgentTaskDetail[];
  title?: string;
  agentIcons?: Record<string, string>;
  onRecover?: (task: AgentTaskDetail) => void;
  recoveringId?: string;
  onSelectTask?: (task: AgentTaskDetail) => void;
  className?: string;
}) {
  const [doneOpen, setDoneOpen] = useState(false);
  const doneListId = useId();

  if (tasks.length === 0) return null;

  const attention = tasks.filter((t) => t.state === "blocked" || t.state === "failed");
  const active = tasks.filter((t) => ["running", "queued", "waiting"].includes(t.state));
  const done = tasks.filter((t) => t.state === "succeeded" || t.state === "cancelled");
  const succeededCount = tasks.filter((t) => t.state === "succeeded").length;

  return (
    <section
      aria-label={title}
      className={cn("min-w-0 space-y-2", className)}
      data-slot="task-pool"
    >
      <div className="flex items-center justify-between gap-2 px-1">
        <h3 className="text-xs text-muted-foreground">{title}</h3>
        <span className="text-xs text-muted-foreground tabular-nums">
          {succeededCount} of {tasks.length} done
        </span>
      </div>

      <div className="space-y-0.5 rounded-md border border-border/70 bg-wash-subtle p-1.5">
        {attention.map((task) => (
          <TaskRow
            iconName={task.agent ? agentIcons?.[task.agent] : undefined}
            key={task.id}
            onRecover={onRecover}
            onSelect={onSelectTask}
            recovering={recoveringId === task.id}
            task={task}
          />
        ))}

        {active.map((task) => (
          <TaskRow
            iconName={task.agent ? agentIcons?.[task.agent] : undefined}
            key={task.id}
            onRecover={onRecover}
            onSelect={onSelectTask}
            recovering={recoveringId === task.id}
            task={task}
          />
        ))}

        {done.length > 0 && (
          <div
            className={cn(
              (attention.length > 0 || active.length > 0) && "border-t border-border/60 pt-1"
            )}
          >
            <button
              aria-controls={doneListId}
              aria-expanded={doneOpen}
              className="flex h-7 w-full cursor-pointer items-center gap-2 rounded-sm px-2.5 text-left text-xs text-muted-foreground transition-colors duration-150 hover:bg-wash-raised hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring/60 focus-visible:outline-none"
              onClick={() => setDoneOpen((v) => !v)}
              type="button"
            >
              <Icon.chevronRight
                aria-hidden
                className={cn(
                  "size-3 transition-transform duration-150 motion-reduce:transition-none",
                  doneOpen && "rotate-90"
                )}
              />
              <span>{done.length} done</span>
            </button>

            <div
              className={cn(
                "grid transition-[grid-template-rows,opacity] ease-out motion-reduce:transition-none",
                doneOpen
                  ? "grid-rows-[1fr] opacity-100 duration-200"
                  : "grid-rows-[0fr] opacity-0 duration-150"
              )}
              id={doneListId}
              inert={!doneOpen}
            >
              <div className="min-h-0 overflow-hidden">
                <div className="space-y-0.5 pt-0.5">
                  {done.map((task) => (
                    <TaskRow
                      iconName={task.agent ? agentIcons?.[task.agent] : undefined}
                      key={task.id}
                      onRecover={onRecover}
                      onSelect={onSelectTask}
                      recovering={recoveringId === task.id}
                      task={task}
                    />
                  ))}
                </div>
              </div>
            </div>
          </div>
        )}
      </div>
    </section>
  );
}
