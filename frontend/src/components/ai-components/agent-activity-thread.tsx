import { useEffect, useState } from "react";

import { useQuery } from "@tanstack/react-query";
import { useNavigate } from "@tanstack/react-router";

import api from "@/client";
import { EvalRunCard, JobCard } from "@/components/entity-ref/cards";
import {
  EntityCardMissing,
  EntityCardShell,
  EntityCardSkeleton,
  Row,
} from "@/components/entity-ref/shell";
import { Card } from "@/components/ui/card";
import { Icon } from "@/components/ui/icons";
import { nativeActionActive, useLiveDetail } from "@/hooks/use-live-detail";
import { StatusBadge } from "@/lib/job-status";
import { cn } from "@/lib/utils";
import { newWorkspaceTab, workspaceTabDestination } from "@/lib/workspace-navigation";
import type { AgentTaskDetail } from "@/openapi";
import { AgentCellPreview, activityCells } from "./agent-cell-preview";
import { AgentPlan, planView } from "./agent-plan";
import {
  type AgentRunRef,
  actionRefs,
  type EntityIndex,
  extractAgentRunRefs,
  indexEntities,
  interactionRefs,
} from "./agent-run-refs";
import { AgentWorkspaceOutput, WorkspaceFiles } from "./agent-workspace-output";
import { ChatInlineCitation, type CitationKind } from "./chat-inline-citation";
import { FileDiff } from "./file-diff";
import { isRunning, STATE_WORD } from "./inbox-runs";
import { plainRefs, RefText } from "./ref-text";
import { ThinkingState, type ThinkingStep } from "./thinking-state";
import { summarizeToolResult, textPair } from "./tool-call-card";

type TaskAction = AgentTaskDetail["actions"][number];

const QUIET = new Set(["wait", "finish"]);

const LABEL: Record<string, string> = {
  continue_assignment: "Update assignment",
  execute_workspace: "Execute workspace",
  finish: "Check deliverables",
  inspect_plan: "Inspect plan",
  inspect_signals: "Signals",
  prepare_dataset: "Prepare dataset",
  query_dataset_version: "Query dataset",
  read_project_records: "Project records",
  revise_plan: "Update plan",
  search_tools: "Search tools",
  train_model: "Model training",
};

function labelFor(operation: string): string {
  return (
    LABEL[operation] ?? operation.replaceAll("_", " ").replace(/^./, (char) => char.toUpperCase())
  );
}

function clip(text: string, maxLen = 280): string {
  const clean = text.replace(/\s+/g, " ").trim();
  if (!clean) return "";
  return clean.length <= maxLen ? clean : `${clean.slice(0, maxLen - 1).trimEnd()}…`;
}

function actionStatus(action: TaskAction, live: boolean) {
  const native = action.result?.native_execution?.state;
  if (native === "cancelled" || native === "failed") return "error";
  if (nativeActionActive(action)) return "active";
  if (
    action.state === "failed" ||
    action.state === "cancelled" ||
    action.result?.state === "failed"
  )
    return "error";
  if (action.state === "succeeded" || action.result?.state === "completed") return "done";
  return live &&
    (["running", "queued", "prepared"].includes(action.state) || action.result?.state === "running")
    ? "active"
    : "pending";
}

function descendants(root: AgentTaskDetail, tasks: AgentTaskDetail[]): AgentTaskDetail[] {
  const byParent = new Map<string, AgentTaskDetail[]>();
  for (const task of tasks) {
    if (!task.parent || task.id === root.id) continue;
    const group = byParent.get(task.parent) ?? [];
    group.push(task);
    byParent.set(task.parent, group);
  }
  const out: AgentTaskDetail[] = [];
  const walk = (id: string) => {
    for (const child of byParent.get(id) ?? []) {
      out.push(child);
      walk(child.id);
    }
  };
  walk(root.id);
  return out;
}

type TimelineItem =
  | { at: number; kind: "event"; id: string; text: string; blocked: boolean }
  | { at: number; kind: "action"; action: TaskAction };

function timeline(task: AgentTaskDetail, actions: TaskAction[]): TimelineItem[] {
  const items: TimelineItem[] = [];
  const revisions = new Set<string>();
  for (const event of task.activity) {
    const blocked = event.kind === "dependency_needed";
    const payload = event.payload;
    const recovered =
      event.kind === "acceptance_recorded" &&
      payload?.result?.status === "accepted" &&
      typeof payload?.request?.cause === "string" &&
      payload.request.cause.startsWith("recovery:");
    const text = recovered
      ? `Recovered verified output · ${payload.request.obligation_key.replaceAll("_", " ")}`
      : blocked
        ? payload?.input?.reason
        : (payload?.summary ??
          payload?.note ??
          (event.kind === "plan_updated" && payload?.action ? payload.reason : undefined));
    if (typeof text !== "string" || !text.trim()) continue;
    if (event.kind === "plan_updated" && payload.action) revisions.add(payload.action);
    const key = payload?.input?.assignment?.key;
    const prefix = blocked && typeof key === "string" ? `${labelFor(key)} · ` : "";
    items.push({
      at: event.createdAt.getTime(),
      blocked,
      id: `event-${event.id}`,
      kind: "event",
      text: prefix + clip(text),
    });
  }
  for (const action of actions) {
    if (action.state === "succeeded" && (QUIET.has(action.operation) || revisions.has(action.id)))
      continue;
    items.push({ action, at: action.createdAt.getTime(), kind: "action" });
  }
  return items.sort((left, right) => left.at - right.at);
}

const CHIP_KIND: Record<
  Exclude<AgentRunRef["kind"], "agentRun" | "trace" | "project">,
  CitationKind
> = {
  capability: "Capability",
  dataset: "Dataset",
  evalRun: "Evaluation run",
  job: "Training run",
  model: "Model",
};

function chipHref(ref: AgentRunRef, projectId: string): string | undefined {
  const params = new URLSearchParams({ projectId });
  if (ref.kind === "dataset") {
    params.set("workspaceTab", newWorkspaceTab(`/datasets/${ref.id}`));
    if (ref.cellId) params.set("cell", ref.cellId);
    return `/datasets/${ref.id}?${params}`;
  }
  if (ref.kind === "job") {
    params.set("workspaceTab", newWorkspaceTab("/training"));
    params.set("job", ref.id);
    return `/training?${params}`;
  }
  if (ref.kind === "evalRun") {
    if (ref.evaluationFormat) params.set("format", ref.evaluationFormat);
    params.set("workspaceTab", newWorkspaceTab(`/evaluations/runs/${ref.id}`));
    return `/evaluations/runs/${ref.id}?${params}`;
  }
  if (ref.kind === "model") {
    params.set("workspaceTab", newWorkspaceTab(`/inference/${ref.id}`));
    return `/inference/${ref.id}?${params}`;
  }
  if (ref.kind === "capability") {
    params.set("workspaceTab", newWorkspaceTab(`/capabilities/${ref.id}`));
    return `/capabilities/${ref.id}?${params}`;
  }
  return;
}

function EffectChips({ projectId, refs }: { projectId: string; refs: AgentRunRef[] }) {
  const navigate = useNavigate();
  const chips = refs.flatMap((ref) => {
    if (ref.kind === "agentRun" || ref.kind === "trace" || ref.kind === "project") return [];
    if (
      ref.kind === "job" &&
      ref.state !== "running" &&
      ref.state !== "queued" &&
      ref.state !== "succeeded"
    )
      return [];
    const href = chipHref(ref, projectId);
    const kind = ref.kind === "dataset" && ref.cellId ? "Dataset version" : CHIP_KIND[ref.kind];
    return href ? [{ href, kind, label: ref.label, ref }] : [];
  });
  if (chips.length === 0) return null;
  return (
    <div className="flex flex-wrap gap-1">
      {chips.map((chip) => (
        <ChatInlineCitation
          key={`${chip.ref.kind}:${chip.ref.id}:${chip.ref.cellId ?? ""}`}
          target={{
            kind: chip.kind,
            onOpen: () => void navigate(workspaceTabDestination(chip.href)),
            title: chip.label,
          }}
        >
          {chip.label}
        </ChatInlineCitation>
      ))}
    </div>
  );
}

function namedRefs(index: EntityIndex): AgentRunRef[] {
  const refs: AgentRunRef[] = [];
  for (const [id, label] of index.datasetLabel) {
    refs.push({ id, kind: "dataset", label: label || "Dataset" });
  }
  for (const [cellId, cell] of index.cell) {
    if (!cell.datasetId) continue;
    refs.push({
      cellId,
      id: cell.datasetId,
      kind: "dataset",
      label: cell.label || index.datasetLabel.get(cell.datasetId) || "Dataset version",
    });
  }
  return refs;
}

function stepsFor(
  task: AgentTaskDetail,
  actions: TaskAction[],
  live: boolean,
  index: EntityIndex,
  refs: AgentRunRef[]
): ThinkingStep[] {
  const steps: ThinkingStep[] = [];
  let group: TaskAction[] = [];

  const flush = () => {
    if (group.length === 0) return;
    const latest = group.at(-1)!;
    const status = actionStatus(latest, live);
    const result = latest.result;
    const diff = textPair(result);
    const workspace =
      !result?.unavailable &&
      ((latest.operation === "execute_workspace" && result?.plan) ||
        (latest.operation === "prepare_dataset" && typeof result?.plan?.python === "string") ||
        (["inspect_workspace", "inspect_agent_artifact"].includes(latest.operation) &&
          typeof result?.content?.text === "string"));
    const summary = result?.unavailable
      ? "Details unavailable"
      : typeof result?.error === "string"
        ? clip(result.error)
        : summarizeToolResult(latest);
    const name = typeof result?.name === "string" ? result.name : "";
    const detail =
      latest.operation === "describe_operation" && name
        ? labelFor(name)
        : latest.operation === "inspect_agent_artifact" && name
          ? name
          : latest.operation === "query_dataset_version" &&
              result?.columns?.[0] === "name" &&
              result?.columns?.[1] === "type" &&
              Array.isArray(result.rows)
            ? result.rows
                .map((row: { name?: string }) => row?.name)
                .filter(Boolean)
                .join(", ") + (result.has_more ? "…" : "")
            : summary;
    const seen = new Set<string>();
    const chips = group.flatMap((action) =>
      interactionRefs(action.operation, action.result, action.state, index).filter((ref) => {
        const key = `${ref.kind}:${ref.id}:${ref.cellId ?? ""}`;
        if (seen.has(key)) return false;
        seen.add(key);
        return true;
      })
    );
    steps.push({
      content:
        workspace || diff || chips.length > 0 ? (
          <>
            {workspace && (
              <AgentWorkspaceOutput
                action={latest}
                status={
                  status === "done"
                    ? "success"
                    : status === "active"
                      ? "running"
                      : status === "error"
                        ? "failed"
                        : "stopped"
                }
              />
            )}
            {diff && <FileDiff {...diff} />}
            {chips.length > 0 && <EffectChips projectId={task.project} refs={chips} />}
          </>
        ) : undefined,
      detail:
        detail && (!workspace || result?.error) ? (
          <RefText projectId={task.project} refs={refs} text={detail} />
        ) : undefined,
      id: group[0].id,
      label:
        workspace && typeof result.plan?.title === "string"
          ? result.plan.title
          : labelFor(latest.operation),
      stateLabel:
        group.length > 1
          ? String(group.length)
          : latest.createdAt.toLocaleTimeString([], {
              hour: "2-digit",
              minute: "2-digit",
              second: "2-digit",
            }),
      status,
      tool: latest.operation,
    });
    group = [];
  };

  for (const item of timeline(task, actions)) {
    if (item.kind === "event") {
      flush();
      steps.push({
        id: item.id,
        label: plainRefs(item.text, task.project, refs),
        labelNode: <RefText projectId={task.project} refs={refs} text={item.text} />,
        status: item.blocked ? "error" : "done",
      });
      continue;
    }
    const current = group.at(-1);
    if (
      current &&
      (current.operation !== item.action.operation ||
        actionStatus(current, live) !== actionStatus(item.action, live) ||
        textPair(current.result) ||
        textPair(item.action.result) ||
        current.result?.plan ||
        item.action.result?.plan ||
        current.state === "failed" ||
        current.operation === "inspect_workspace" ||
        current.operation === "inspect_agent_artifact" ||
        current.operation === "describe_operation")
    )
      flush();
    group.push(item.action);
  }
  flush();

  return steps;
}

function AgentTurn({
  task,
  actions,
  live,
  index,
  refs,
}: {
  task: AgentTaskDetail;
  actions: TaskAction[];
  live: boolean;
  index: EntityIndex;
  refs: AgentRunRef[];
}) {
  const [open, setOpen] = useState(live);
  useEffect(() => {
    setOpen(live);
  }, [live]);
  const steps = stepsFor(task, actions, live, index, refs);
  const scripts = new Map<string, string>();
  const revisions = actions.flatMap((action) => {
    const plan = action.result?.plan;
    if (
      action.operation !== "prepare_dataset" ||
      typeof plan?.python !== "string" ||
      !plan.source ||
      !plan.name
    )
      return [];
    const key = JSON.stringify([plan.source, plan.source_fingerprint, plan.name]);
    const before = scripts.get(key);
    scripts.set(key, plan.python);
    if (before === undefined || before === plan.python) return [];
    return [
      <FileDiff
        after={plan.python}
        before={before}
        file={`${plan.name} · transform.py`}
        key={action.id}
      />,
    ];
  });
  const pending = task.result?.pending_operations;
  const calls = task.result?.usage?.call_budget_consumed;
  const revision = task.result?.assignment?.revision;
  const status =
    task.state === "waiting" && Array.isArray(pending) && pending.length
      ? `Waiting for ${pending.map((op: string) => op.replaceAll("_", " ")).join(", ")}`
      : task.decisionState === "calling" && live
        ? "Model responding"
        : task.decisionState === "prepared" && live
          ? "Preparing model call"
          : (STATE_WORD[task.state] ?? task.state);
  return (
    <div className="min-w-0" data-slot="agent-turn" data-state={live ? "live" : "closed"}>
      <ThinkingState
        classNames={{ root: "border border-border/70 bg-transparent p-2" }}
        label={task.name}
        mark="run"
        meta={
          <span
            className={cn(
              "text-xs tabular-nums text-muted-foreground",
              task.state === "failed" && "text-destructive",
              task.state === "succeeded" && "text-success",
              live && "text-info"
            )}
          >
            {revision > 1 && `Resumed · revision ${revision} · `}
            {task.parent &&
              typeof calls === "number" &&
              `${calls}${task.modelCallLimit != null ? ` / ${task.modelCallLimit}` : ""} calls · `}
            {status}
          </span>
        }
        onOpenChange={setOpen}
        open={open}
        recent={live ? 4 : undefined}
        status={live ? "working" : task.state === "succeeded" ? "done" : "error"}
        statusMarks
        steps={steps}
      />
      <WorkspaceFiles actions={actions} open={open} />
      {revisions.length > 0 && <div className="mt-2 space-y-2">{revisions}</div>}
    </div>
  );
}

function RunSummary({ root }: { root: AgentTaskDetail }) {
  const usage = root.result?.usage;
  const calls = usage?.call_budget_consumed;
  const limit = root.modelCallLimit;
  const tools = usage?.tool_calls;
  const cost = usage?.recorded_decision_usd;
  const agents = usage?.decisions_by_agent;
  const open = root.result?.open_obligations;
  const missing = Array.isArray(open)
    ? open.filter((item): item is string => typeof item === "string")
    : [];
  return (
    <>
      {typeof calls === "number" && (
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1 px-1 text-xs tabular-nums text-muted-foreground">
          <span
            className={cn(
              "inline-flex items-center gap-1.5",
              root.result?.reason === "step_limit" && "text-warning"
            )}
          >
            <Icon.overmind aria-hidden className="size-3.5" />
            <span>
              {calls}
              {typeof limit === "number" && ` / ${limit}`} model calls
            </span>
          </span>
          {cost != null && Number.isFinite(Number(cost)) && (
            <span>${Number(cost).toFixed(4)} recorded model cost</span>
          )}
          {typeof tools === "number" && (
            <span className="inline-flex items-center gap-1.5">
              <Icon.terminal aria-hidden className="size-3.5" />
              {tools} tool calls
            </span>
          )}
          {Array.isArray(agents) && agents.length > 1 && (
            <div
              aria-label="Model calls by agent"
              className="flex w-full flex-wrap gap-x-3 gap-y-1"
            >
              {agents.map(({ agent, name, calls }) => (
                <span className="wrap-anywhere" key={agent ?? "lead"}>
                  {name} · {calls} {calls === 1 ? "call" : "calls"}
                </span>
              ))}
            </div>
          )}
        </div>
      )}
      {missing.map((key) => {
        const event = [...root.activity]
          .reverse()
          .find(
            (item) =>
              item.kind === "acceptance_recorded" && item.payload?.request?.obligation_key === key
          );
        const reason = event?.payload?.result?.reasons?.[0];
        return (
          <div
            className="flex items-start gap-2 rounded-sm bg-warning/10 p-2 text-xs text-warning"
            key={key}
          >
            <Icon.warning className="mt-0.5 size-3.5 shrink-0" />
            <div className="min-w-0 wrap-anywhere">
              <div>{labelFor(key)} · Incomplete</div>
              {reason?.code === "wrong_producer" ? (
                <div className="mt-1 text-foreground">
                  The output was rejected because its author didn’t match the assigned producer.
                </div>
              ) : (
                typeof reason?.detail === "string" && (
                  <div className="mt-1 text-foreground">{reason.detail}</div>
                )
              )}
            </div>
          </div>
        );
      })}
    </>
  );
}

function WorkshopRun({ id }: { id: string }) {
  const { data, isPending } = useQuery({
    queryFn: ({ signal }) => api.workshopTasks.workshopTasksRetrieve({ id }, { signal }),
    queryKey: ["workshop-task", id],
  });
  useLiveDetail(
    "workshop-task",
    id,
    !!data && ["queued", "preparing", "running"].includes(data.state)
  );
  if (isPending) return <EntityCardSkeleton kind="dataset" name="Data Workshop" />;
  if (!data) return <EntityCardMissing kind="dataset" name="Data Workshop" />;
  return (
    <EntityCardShell
      footer={<StatusBadge fallback="unknown" status={data.state} />}
      kind="dataset"
      name={data.objective}
      subtitle="Data Workshop"
    >
      <Row label="Step">{data.step}</Row>
      {typeof data.result?.activity === "string" && (
        <Row label="Activity">{data.result.activity}</Row>
      )}
    </EntityCardShell>
  );
}

const RUN_OPERATIONS = new Set([
  "train_model",
  "evaluate",
  "repair_evaluation_cells",
  "benchmark_checkpoint",
  "assemble_dataset",
  "prepare_dataset",
]);

function RunCards({ family }: { family: AgentTaskDetail[] }) {
  const navigate = useNavigate();
  const cards = new Map<string, React.ReactNode>();
  for (const task of family) {
    for (const action of task.actions) {
      if (!RUN_OPERATIONS.has(action.operation) || action.result?.unavailable) continue;
      const result = action.result;
      if (action.operation === "assemble_dataset" && typeof result?.workshop === "string") {
        cards.set(result.workshop, <WorkshopRun id={result.workshop} />);
        continue;
      }
      const runs = actionRefs(action.operation, result, action.state).filter((ref) =>
        action.operation === "train_model"
          ? ref.kind === "job" && ref.id === result?.job
          : action.operation === "benchmark_checkpoint"
            ? ref.kind === "evalRun" && ref.id === result?.evaluation
            : ref.kind === "evalRun" && Array.isArray(result?.runs)
      );
      for (const ref of runs) {
        const href = chipHref(ref, task.project);
        if (!href) continue;
        const title = result?.plan?.name ?? result?.plan?.request?.name;
        const name = typeof title === "string" ? title : ref.label;
        cards.set(
          ref.kind + ref.id,
          <>
            {ref.kind === "job" ? (
              <JobCard id={ref.id} name={name} />
            ) : (
              <EvalRunCard evaluationFormat={ref.evaluationFormat} id={ref.id} name={name} />
            )}
            <button
              aria-label={`Open ${ref.kind === "job" ? "training" : "evaluation"} run · ${name}`}
              className="absolute inset-0 rounded-md hover:bg-wash-subtle focus-visible:ring-2 focus-visible:ring-ring"
              onClick={() => void navigate(workspaceTabDestination(href))}
              type="button"
            />
          </>
        );
      }
      if (!runs.length && actionStatus(action, isRunning(task.state)) === "active") {
        const plan = result?.plan;
        const kind =
          action.operation === "train_model"
            ? "job"
            : action.operation.endsWith("_dataset")
              ? "dataset"
              : "evalRun";
        const status =
          action.state === "prepared"
            ? "preparing"
            : action.state === "queued"
              ? "queued"
              : "running";
        cards.set(
          action.id,
          <EntityCardShell
            footer={<StatusBadge fallback="unknown" status={status} />}
            kind={kind}
            name={typeof plan?.name === "string" ? plan.name : labelFor(action.operation)}
          >
            <Row label="Agent">{task.name}</Row>
            {typeof plan?.model === "string" && <Row label="Model">{plan.model}</Row>}
            {typeof plan?.mode === "string" && <Row label="Mode">{plan.mode}</Row>}
          </EntityCardShell>
        );
      }
    }
  }
  return (
    <>
      {[...cards].map(([key, card]) => (
        <Card
          className="relative min-w-0 overflow-hidden motion-safe:animate-in motion-safe:fade-in"
          key={key}
        >
          {card}
        </Card>
      ))}
    </>
  );
}

function agentNames(tasks: AgentTaskDetail[]): Map<string, string> {
  const names = new Map<string, string>();
  for (const task of tasks) {
    if (task.agent) names.set(task.agent, task.name);
  }
  return names;
}

export function AgentActivityThread({
  root,
  tasks,
}: {
  root: AgentTaskDetail;
  tasks: AgentTaskDetail[];
}) {
  const family = [root, ...descendants(root, tasks)].sort(
    (left, right) => left.createdAt.getTime() - right.createdAt.getTime()
  );
  const navigate = useNavigate();
  const cells = activityCells(family);
  const index = indexEntities(family.flatMap((task) => task.actions));
  for (const cell of cells) {
    index.datasetLabel.set(cell.dataset, cell.dataset_name);
    index.cell.set(cell.cell, { datasetId: cell.dataset, label: cell.title });
  }
  const refs = [...extractAgentRunRefs(root, family), ...namedRefs(index)];
  const plan = planView(root, family, agentNames(family));
  const turns = family
    .map((task) => ({
      actions: task.actions
        .slice()
        .sort((left, right) => left.createdAt.getTime() - right.createdAt.getTime()),
      task,
    }))
    .filter(
      (turn) =>
        turn.actions.length > 0 || turn.task.activity.length > 0 || isRunning(turn.task.state)
    );

  if (turns.length === 0 && !plan && !cells.length && !root.result?.usage) return null;

  return (
    <div className="flex min-w-0 flex-col gap-3" data-slot="agent-activity-thread">
      {plan && (
        <AgentPlan
          phase={plan.phase}
          projectId={root.project}
          refs={refs}
          steps={plan.steps}
          title={plan.title}
        />
      )}
      <RunSummary root={root} />
      <ol aria-label="Agent activity" className="m-0 flex list-none flex-col gap-3 p-0">
        {turns.map((turn) => (
          <li className="min-w-0" key={turn.task.id}>
            <AgentTurn
              actions={turn.actions}
              index={index}
              live={isRunning(turn.task.state)}
              refs={refs}
              task={turn.task}
            />
          </li>
        ))}
      </ol>
      <RunCards family={family} />
      {cells.map((cell) => (
        <AgentCellPreview
          cell={cell}
          key={cell.cell}
          onOpen={() => {
            const href = chipHref(
              { cellId: cell.cell, id: cell.dataset, kind: "dataset", label: cell.title },
              root.project
            );
            if (href) void navigate(workspaceTabDestination(href));
          }}
        />
      ))}
    </div>
  );
}
