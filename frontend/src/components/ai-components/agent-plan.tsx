import { useState } from "react";

import { Icon } from "@/components/ui/icons";
import { Progress } from "@/components/ui/progress";
import { Spinner } from "@/components/ui/spinner";
import { cn } from "@/lib/utils";
import type { AgentTaskDetail } from "@/openapi";
import type { AgentRunRef } from "./agent-run-refs";
import { RefText } from "./ref-text";

export type PlanStepStatus = "pending" | "active" | "done" | "error" | "cancelled";

export type PlanPhase = "drafting" | "running" | "finished" | "stopped";

export type PlanStep = {
  id: string;
  label: string;
  detail?: string;
  tool?: string;
  status: PlanStepStatus;
};

export type PlanView = {
  phase: PlanPhase;
  title: string;
  steps: PlanStep[];
};

function asRecord(value: unknown): Record<string, unknown> | null {
  return value && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

function text(value: unknown): string {
  return typeof value === "string" ? value.replace(/\s+/g, " ").trim() : "";
}

function clip(value: string, maxLen = 180): string {
  return value.length <= maxLen ? value : `${value.slice(0, maxLen - 1).trimEnd()}…`;
}

type RawPlan = {
  revision: number;
  at: number;
  assignments: Record<string, unknown>[];
  obligations: Record<string, unknown>[];
};

function rawPlan(value: unknown, at: number): RawPlan | null {
  const record = asRecord(value);
  if (!record || typeof record.revision !== "number") return null;
  const rows = (items: unknown) =>
    Array.isArray(items)
      ? items.flatMap((item) => {
          const row = asRecord(item);
          return row ? [row] : [];
        })
      : [];
  const assignments = rows(record.assignments);
  const obligations = rows(record.obligations);
  if (assignments.length === 0 && obligations.length === 0) return null;
  return { assignments, at, obligations, revision: record.revision };
}

function statusFor(state: string | undefined): PlanStepStatus {
  if (state === "delivered") return "done";
  if (state === "unmet") return "error";
  if (state === "cancelled") return "cancelled";
  if (state === "running") return "active";
  return "pending";
}

function planSteps(tasks: AgentTaskDetail[], names: ReadonlyMap<string, string>): PlanStep[] {
  let plan: RawPlan | null = null;
  const consider = (next: RawPlan | null) => {
    if (!next) return;
    if (
      !plan ||
      next.revision > plan.revision ||
      (next.revision === plan.revision && next.at >= plan.at)
    ) {
      plan = next;
    }
  };
  for (const task of tasks) {
    for (const event of task.activity) {
      if (event.kind === "plan_updated")
        consider(rawPlan(event.payload, event.createdAt.getTime()));
    }
    for (const action of task.actions) {
      if (action.operation === "inspect_plan") {
        consider(rawPlan(action.result, action.createdAt.getTime()));
      }
    }
  }
  if (!plan) return [];
  const current = plan as RawPlan;

  const obligation = new Map<
    string,
    { description: string; operation?: string; order: number; revision: number }
  >();
  current.obligations.forEach((item, order) => {
    const key = text(item.key);
    const description = text(item.description);
    const revision = typeof item.revision === "number" ? item.revision : 0;
    const operation = text(item.operation) || undefined;
    if (!key || !description) return;
    const prev = obligation.get(key);
    if (!prev || revision >= prev.revision)
      obligation.set(key, { description, operation, order, revision });
  });

  const owner = new Map<
    string,
    { agentId?: string; brief?: string; revision: number; state: string }
  >();
  for (const item of current.assignments) {
    const state = text(item.state) || "planned";
    if (state === "superseded") continue;
    const agentId = text(item.agent_id) || undefined;
    const brief = text(item.brief) || undefined;
    const refs = Array.isArray(item.obligation_ids) ? item.obligation_ids : [];
    for (const ref of refs) {
      const row = asRecord(ref);
      const key = text(row?.key);
      const revision = typeof row?.revision === "number" ? row.revision : 0;
      if (!key) continue;
      const prev = owner.get(key);
      if (!prev || revision >= prev.revision) owner.set(key, { agentId, brief, revision, state });
    }
  }

  if (obligation.size > 0) {
    return [...obligation.entries()]
      .sort((left, right) => left[1].order - right[1].order)
      .flatMap(([key, item]) => {
        const held = owner.get(key);
        const status = statusFor(held?.state);
        if (status === "cancelled") return [];
        const label = clip(item.description);
        const brief =
          held?.brief && held.brief !== item.description ? clip(held.brief, 140) : undefined;
        const ownerName = held?.agentId ? names.get(held.agentId) : undefined;
        return [
          {
            detail: brief,
            id: key,
            label,
            status,
            tool: item.operation ?? ownerName,
          },
        ];
      });
  }

  const assignments = new Map<
    string,
    { agentId?: string; brief: string; order: number; revision: number; state: string }
  >();
  current.assignments.forEach((item, order) => {
    const key = text(item.key);
    const brief = text(item.brief);
    const state = text(item.state) || "planned";
    const revision = typeof item.revision === "number" ? item.revision : 0;
    if (!key || !brief || state === "superseded") return;
    const prev = assignments.get(key);
    if (!prev || revision >= prev.revision) {
      assignments.set(key, {
        agentId: text(item.agent_id) || undefined,
        brief,
        order,
        revision,
        state,
      });
    }
  });
  return [...assignments.entries()]
    .sort((left, right) => left[1].order - right[1].order)
    .flatMap(([key, item]) => {
      const status = statusFor(item.state);
      if (status === "cancelled") return [];
      return [
        {
          id: key,
          label: clip(item.brief),
          status,
          tool: item.agentId ? names.get(item.agentId) : undefined,
        },
      ];
    });
}

const LIVE = new Set(["queued", "running", "waiting"]);

export function planView(
  root: AgentTaskDetail,
  tasks: AgentTaskDetail[],
  names: ReadonlyMap<string, string>
): PlanView | null {
  const steps = planSteps(tasks, names);
  const title = root.objective;
  const live = LIVE.has(root.state);
  if (steps.length === 0) return live && title ? { phase: "drafting", steps, title } : null;
  const failed = steps.some((step) => step.status === "error");
  const moving = steps.some((step) => step.status === "active");
  const complete = steps.every((step) => step.status === "done");
  if (complete || (root.state === "succeeded" && !moving && !failed)) {
    return { phase: "finished", steps, title };
  }
  if (!live)
    return {
      phase: "stopped",
      steps: steps.map((step) =>
        step.status === "active" || root.result?.open_obligations?.includes?.(step.id)
          ? { ...step, status: "error" }
          : step
      ),
      title,
    };
  return { phase: "running", steps, title };
}

function PlanMark({ status }: { status: PlanStepStatus }) {
  if (status === "done") {
    return (
      <span className="inline-flex size-4.5 items-center justify-center rounded-xs bg-success/10 text-success">
        <Icon.success aria-hidden className="size-3" />
      </span>
    );
  }
  if (status === "error" || status === "cancelled") {
    return (
      <span className="inline-flex size-4.5 items-center justify-center rounded-xs bg-destructive/10 text-destructive">
        <Icon.failed aria-hidden className="size-3" />
      </span>
    );
  }
  if (status === "active") {
    return (
      <span className="inline-flex size-4.5 items-center justify-center rounded-xs bg-info/10 text-info">
        <Spinner size="sm" />
      </span>
    );
  }
  return <Icon.circle aria-hidden className="size-3.5 text-muted-foreground" />;
}

export function AgentPlan({
  phase,
  projectId,
  refs = [],
  steps,
  title,
}: PlanView & { projectId?: string; refs?: AgentRunRef[] }) {
  const done = steps.filter((step) => step.status === "done").length;
  const total = steps.length;
  const activeAt = steps.findIndex((step) => step.status === "active");
  const current = activeAt >= 0 ? activeAt + 1 : Math.min(done + 1, Math.max(total, 1));
  const percent = total === 0 ? 0 : Math.round((done / total) * 100);
  const [open, setOpen] = useState(true);
  const body =
    phase === "drafting" ? (
      <p className="m-0 mt-2 text-xs text-muted-foreground">Drafting the plan…</p>
    ) : (
      <>
        <Progress
          className={cn("mt-2", phase === "finished" ? "[&>div]:bg-success" : "[&>div]:bg-info")}
          label={phase === "finished" ? `${total} of ${total}` : `${done} of ${total}`}
          percent={phase === "finished" ? 100 : percent}
        />
        <ol className="m-0 mt-2 flex list-none flex-col gap-1 p-0">
          {steps.map((step) => (
            <li
              className={cn(
                "flex min-w-0 items-start gap-2 rounded-sm px-1.5 py-1",
                step.status === "active" && "bg-muted"
              )}
              data-status={step.status}
              key={step.id}
            >
              <PlanMark status={step.status} />
              <span className="min-w-0 flex-1">
                <span className="flex min-w-0 items-baseline justify-between gap-2">
                  <span className="min-w-0 text-xs text-foreground">
                    <RefText projectId={projectId} refs={refs} text={step.label} />
                  </span>
                  {step.tool && (
                    <span className="shrink-0 text-xs text-muted-foreground">{step.tool}</span>
                  )}
                </span>
                {step.detail && step.status === "active" && (
                  <span className="mt-0.5 block text-xs leading-4 text-muted-foreground">
                    <RefText projectId={projectId} refs={refs} text={step.detail} />
                  </span>
                )}
              </span>
            </li>
          ))}
        </ol>
        {phase === "running" && (
          <p className="m-0 mt-2 text-xs text-muted-foreground">
            Step {current} of {total}
          </p>
        )}
        {phase === "finished" && (
          <p className="m-0 mt-2 text-xs text-muted-foreground">
            Finished {total} {total === 1 ? "step" : "steps"}
          </p>
        )}
      </>
    );
  return (
    <section
      aria-label="Plan"
      className="rounded-md border border-border/70 bg-card p-3"
      data-phase={phase}
      data-slot="agent-plan"
      data-state={open ? "open" : "closed"}
    >
      <div className="relative flex min-w-0 items-center gap-2">
        <button
          aria-expanded={open}
          aria-label={open ? "Collapse plan" : "Expand plan"}
          className="absolute inset-0 rounded-md border-0 bg-transparent p-0 focus-visible:ring-2 focus-visible:ring-ring/50 focus-visible:outline-none"
          onClick={() => setOpen((value) => !value)}
          type="button"
        />
        <span className="pointer-events-none inline-flex size-6 shrink-0 items-center justify-center rounded-md bg-muted">
          {phase === "finished" ? (
            <Icon.success aria-hidden className="size-3.5 text-success" />
          ) : phase === "stopped" ? (
            <Icon.failed aria-hidden className="size-3.5 text-destructive" />
          ) : (
            <Icon.list aria-hidden className="size-3.5 text-foreground" />
          )}
        </span>
        <h2 className="pointer-events-none relative min-w-0 flex-1 truncate text-xs font-medium text-foreground [&_[data-slot=chat-inline-citation]]:pointer-events-auto">
          <RefText projectId={projectId} refs={refs} text={title} />
        </h2>
        <span className="pointer-events-none shrink-0 text-xs text-muted-foreground">
          {phase === "drafting" ? "0 steps" : `${done} of ${total}`}
        </span>
        <Icon.chevronDown
          aria-hidden
          className={cn(
            "pointer-events-none size-3 shrink-0 text-muted-foreground transition-transform duration-150 motion-reduce:transition-none",
            open ? "rotate-0" : "-rotate-90"
          )}
        />
      </div>
      {open ? body : null}
    </section>
  );
}
