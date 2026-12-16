// Adapted from AI SDK Agents task-tray; see NOTICE.md.

import { useEffect, useId, useRef, useState } from "react";

import { useQuery } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
import { AnimatePresence, motion, useReducedMotion } from "motion/react";

import api from "@/client";
import { Icon } from "@/components/ui/icons";
import { Spinner } from "@/components/ui/spinner";
import { cn } from "@/lib/utils";
import type { AgentExecution } from "@/openapi";

const EASE = [0.22, 1, 0.36, 1] as const;

function isWorking(run: AgentExecution): boolean {
  return run.state === "running" || run.state === "queued" || run.state === "waiting";
}

function needsAttention(run: AgentExecution): boolean {
  return run.state === "blocked";
}

export function AgentTaskTray({ projectId }: { projectId: string }) {
  const [open, setOpen] = useState(false);
  const rootRef = useRef<HTMLDivElement>(null);
  const panelId = useId();
  const reduce = useReducedMotion();

  const runs = useQuery({
    enabled: !!projectId,
    queryFn: () =>
      api.agentTasks.agentTasksExecutionsList({
        order: "-date",
        page: 1,
        project: projectId,
      }),
    queryKey: ["agent-tray-runs", projectId],
    refetchInterval: 5000,
  });

  useEffect(() => {
    if (!open) return;
    const onPointerDown = (event: MouseEvent) => {
      if (rootRef.current && !rootRef.current.contains(event.target as Node)) {
        setOpen(false);
      }
    };
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") setOpen(false);
    };
    document.addEventListener("mousedown", onPointerDown);
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("mousedown", onPointerDown);
      document.removeEventListener("keydown", onKeyDown);
    };
  }, [open]);

  const items = runs.data?.results ?? [];
  const blocked = items.filter(needsAttention);
  const active = items.filter(isWorking);
  const visible = [...blocked, ...active].slice(0, 6);

  if (visible.length === 0) return null;

  const pillLabel =
    blocked.length > 0
      ? `${blocked.length} ${blocked.length === 1 ? "agent needs" : "agents need"} attention`
      : `${active.length} ${active.length === 1 ? "agent" : "agents"} working`;

  return (
    <div
      className="pointer-events-none fixed right-5 bottom-5 z-40 flex flex-col items-end gap-2"
      data-slot="task-tray"
      ref={rootRef}
    >
      <AnimatePresence>
        {open && (
          <motion.section
            animate={{ opacity: 1, y: 0 }}
            aria-label="Active agent runs"
            className="pointer-events-auto w-80 max-w-[calc(100vw-2.5rem)] overflow-hidden rounded-md border border-border bg-popover text-popover-foreground"
            exit={{ opacity: 0, y: reduce ? 0 : 6 }}
            id={panelId}
            initial={{ opacity: 0, y: reduce ? 0 : 6 }}
            transition={{ duration: reduce ? 0 : 0.16, ease: EASE }}
          >
            <div className="flex items-center justify-between gap-2 border-b border-border/60 px-3 py-2">
              <span className="text-xs text-foreground">Agent activity</span>
              <Link
                className="text-xs text-muted-foreground transition-colors hover:text-foreground"
                onClick={() => setOpen(false)}
                search={{ projectId }}
                to="/bots"
              >
                Open inbox
              </Link>
            </div>
            <ul className="m-0 max-h-72 divide-y divide-border/60 overflow-y-auto p-0 list-none">
              {visible.map((run) => {
                const isBlocked = needsAttention(run);
                return (
                  <li key={run.id}>
                    <Link
                      className="flex min-w-0 items-start gap-2.5 px-3 py-2.5 transition-colors duration-150 hover:bg-wash-raised focus-visible:bg-wash-raised focus-visible:outline-none"
                      onClick={() => setOpen(false)}
                      search={{ projectId, run: run.id }}
                      to="/bots"
                    >
                      <span className="flex h-4 shrink-0 items-center">
                        {isBlocked ? (
                          <Icon.warning aria-hidden className="size-3.5 text-warning" />
                        ) : (
                          <Spinner size="sm" />
                        )}
                      </span>
                      <span className="min-w-0 flex-1 space-y-0.5">
                        <span className="block truncate text-xs text-foreground">
                          {run.objective}
                        </span>
                        <span className="block truncate text-xs text-muted-foreground">
                          {run.name} · {isBlocked ? "Needs recovery" : run.state}
                        </span>
                      </span>
                    </Link>
                  </li>
                );
              })}
            </ul>
          </motion.section>
        )}
      </AnimatePresence>

      <button
        aria-controls={panelId}
        aria-expanded={open}
        className={cn(
          "pointer-events-auto inline-flex cursor-pointer items-center gap-2 rounded-md border bg-popover px-3 py-1.5 text-xs text-popover-foreground transition-colors duration-150 hover:bg-wash-raised focus-visible:ring-2 focus-visible:ring-ring/60 focus-visible:outline-none",
          blocked.length > 0 ? "border-warning/40" : "border-border"
        )}
        onClick={() => setOpen((current) => !current)}
        type="button"
      >
        {blocked.length > 0 ? (
          <Icon.warning aria-hidden className="size-3.5 text-warning" />
        ) : (
          <Spinner size="sm" />
        )}
        <span>{pillLabel}</span>
        <Icon.chevronUp
          aria-hidden
          className={cn(
            "size-3 text-muted-foreground transition-transform duration-150 motion-reduce:transition-none",
            open && "rotate-180"
          )}
        />
      </button>
    </div>
  );
}
