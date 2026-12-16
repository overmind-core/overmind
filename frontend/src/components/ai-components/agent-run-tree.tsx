import { AnimatePresence, motion, useReducedMotion } from "motion/react";

import { AgentActivityThread } from "@/components/ai-components/agent-activity-thread";
import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import { Spinner } from "@/components/ui/spinner";
import { cn } from "@/lib/utils";
import type { AgentTaskDetail } from "@/openapi";

const ACTIVE_STATES = new Set(["queued", "running", "waiting"]);
const EASE = [0.22, 1, 0.36, 1] as const;

export function isTaskActive(state: string): boolean {
  return ACTIVE_STATES.has(state);
}

/** Shared tinted square badge for ticks, crosses, warnings, and live activity. */
export function StatusSquare({
  state,
  size = "md",
  className,
}: {
  state: string;
  size?: "sm" | "md";
  className?: string;
}) {
  const reduce = useReducedMotion();
  const boxClass = size === "sm" ? "size-4.5 rounded-xs" : "size-5 rounded-sm";
  const iconClass = size === "sm" ? "size-3" : "size-3.5";
  const toneClass =
    state === "succeeded"
      ? "bg-success/10 text-success"
      : state === "failed"
        ? "bg-destructive/10 text-destructive"
        : state === "blocked" || state === "waiting"
          ? "bg-warning/10 text-warning"
          : state === "running" || state === "queued"
            ? "bg-info/10 text-info"
            : "bg-wash-raised text-muted-foreground";

  return (
    <span
      className={cn(
        "relative inline-flex shrink-0 items-center justify-center transition-colors duration-200",
        boxClass,
        toneClass,
        className
      )}
      data-slot="status-square"
      data-state={state}
    >
      <AnimatePresence initial={false} mode="wait">
        <motion.span
          animate={{ filter: "blur(0px)", opacity: 1, scale: 1 }}
          className="inline-flex items-center justify-center"
          exit={{
            filter: reduce ? "blur(0px)" : "blur(2px)",
            opacity: 0,
            scale: reduce ? 1 : 0.75,
          }}
          initial={{
            filter: reduce ? "blur(0px)" : "blur(2px)",
            opacity: 0,
            scale: reduce ? 1 : 0.75,
          }}
          key={state}
          transition={{ duration: reduce ? 0 : 0.18, ease: EASE }}
        >
          {state === "running" || state === "queued" ? (
            <Spinner size="sm" />
          ) : state === "succeeded" ? (
            <Icon.success aria-hidden className={iconClass} />
          ) : state === "failed" ? (
            <Icon.failed aria-hidden className={iconClass} />
          ) : state === "blocked" || state === "waiting" ? (
            <Icon.warning aria-hidden className={iconClass} />
          ) : (
            <Icon.subtract aria-hidden className={iconClass} />
          )}
        </motion.span>
      </AnimatePresence>
    </span>
  );
}

export function AgentRunTree({
  root,
  tasks,
  onStop,
  stopping = false,
  className,
}: {
  root: AgentTaskDetail;
  tasks: AgentTaskDetail[];
  onStop?: () => void;
  stopping?: boolean;
  className?: string;
}) {
  const active = isTaskActive(root.state);

  return (
    <div className={cn("flex min-w-0 flex-col gap-2", className)} data-slot="agent-run-tree">
      {active && onStop && (
        <div className="flex justify-end">
          <Button disabled={stopping} onClick={onStop} size="xs" type="button" variant="secondary">
            {stopping ? <Spinner size="sm" /> : <Icon.stop aria-hidden />}
            Stop
          </Button>
        </div>
      )}
      <AgentActivityThread root={root} tasks={tasks} />
    </div>
  );
}
