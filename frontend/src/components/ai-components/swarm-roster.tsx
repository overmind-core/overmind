import { type ReactNode, useId, useState } from "react";

import { Icon } from "@/components/ui/icons";
import { Spinner } from "@/components/ui/spinner";
import { cn } from "@/lib/utils";

export interface MonitorWorker {
  id: string;
  historyActor?: string;
  name: string;
  role: string;
  state: "working" | "waiting" | "failed" | "blocked" | "cancelled" | "done" | "idle";
  activity: string;
  detail?: string;
  history?: ReactNode;
}
const labels = {
  blocked: "Blocked",
  cancelled: "Cancelled",
  done: "Complete",
  failed: "Failed",
  idle: "Standby",
  waiting: "Waiting",
  working: "Working",
};

export function SwarmRoster({ workers }: { workers: MonitorWorker[] }) {
  const [opened, setOpened] = useState<Record<string, boolean>>({});
  const prefix = useId();
  return (
    <section aria-label="Agent activity" className="min-w-0" data-slot="swarm-roster">
      {workers.length ? (
        <ul className="space-y-1">
          {workers.map((worker) => {
            const open = opened[worker.id] ?? false;
            const detailId = `${prefix}-${worker.id}`;
            return (
              <li key={worker.id}>
                <button
                  aria-controls={detailId}
                  aria-expanded={open}
                  className="flex w-full min-w-0 items-start gap-2.5 rounded-md px-1.5 py-2 text-left outline-none transition-colors hover:bg-accent focus-visible:ring-2 focus-visible:ring-ring"
                  onClick={() => setOpened((current) => ({ ...current, [worker.id]: !open }))}
                  type="button"
                >
                  <span
                    className={cn(
                      "flex size-8 shrink-0 items-center justify-center rounded-md bg-muted",
                      worker.state === "failed" ? "text-error" : "text-cat-3"
                    )}
                  >
                    {worker.state === "working" ? (
                      <Spinner size="sm" />
                    ) : (
                      <Icon.algorithm className="size-4" />
                    )}
                  </span>
                  <span className="flex min-w-0 flex-1 flex-col gap-0.5">
                    <span className="truncate text-sm">{worker.name}</span>
                    <span className="truncate text-xs text-muted-foreground">
                      {worker.activity}
                    </span>
                  </span>
                  <span
                    className={cn(
                      "shrink-0 text-xs",
                      worker.state === "failed"
                        ? "text-error"
                        : worker.state === "working"
                          ? "text-info"
                          : "text-muted-foreground"
                    )}
                  >
                    {worker.state === "working" ? (
                      <span className="sr-only">Working</span>
                    ) : (
                      labels[worker.state]
                    )}
                  </span>
                </button>
                {open && (
                  <div
                    className="space-y-2 pb-2 pl-12 pr-1.5 text-xs motion-safe:animate-in motion-safe:fade-in-0"
                    id={detailId}
                  >
                    {worker.history ?? (
                      <p className="whitespace-pre-wrap break-words rounded-md bg-muted p-3 leading-relaxed">
                        {worker.detail || worker.activity}
                      </p>
                    )}
                  </div>
                )}
              </li>
            );
          })}
        </ul>
      ) : (
        <p className="py-2 text-xs text-muted-foreground">No agent activity.</p>
      )}
    </section>
  );
}
