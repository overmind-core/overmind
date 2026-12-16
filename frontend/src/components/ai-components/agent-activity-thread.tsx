import { useEffect, useState } from "react";

import { useNavigate } from "@tanstack/react-router";

import { newWorkspaceTab, workspaceTabDestination } from "@/lib/workspace-navigation";
import type { AgentTaskDetail } from "@/openapi";
import { AgentPlan, planView } from "./agent-plan";
import {
  type AgentRunRef,
  type EntityIndex,
  extractAgentRunRefs,
  indexEntities,
  interactionRefs,
} from "./agent-run-refs";
import { ChatInlineCitation, type CitationKind } from "./chat-inline-citation";
import { plainRefs, RefText } from "./ref-text";
import { ThinkingState, type ThinkingStep } from "./thinking-state";
import { summarizeToolResult } from "./tool-call-card";

type TaskAction = AgentTaskDetail["actions"][number];

const QUIET = new Set(["wait", "finish", "continue_assignment"]);

const LABEL: Record<string, string> = {
  execute_workspace: "Execute workspace",
  inspect_plan: "Inspect plan",
  inspect_signals: "Signals",
  prepare_dataset: "Prepare dataset",
  query_dataset_version: "Query dataset",
  read_project_records: "Project records",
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

function thoughtText(payload: unknown): string {
  if (!payload || typeof payload !== "object") return "";
  const record = payload as Record<string, unknown>;
  for (const key of ["summary", "note", "reasoning", "thought", "text", "plan", "goal"]) {
    const value = record[key];
    if (typeof value === "string" && value.trim()) return clip(value);
  }
  return "";
}

function inFlight(action: TaskAction): boolean {
  if (action.state === "running" || action.state === "queued") return true;
  const result = action.result;
  if (!result || typeof result !== "object") return false;
  const record = result as Record<string, unknown>;
  if (record.state === "running") return true;
  const progress = record.progress;
  if (!progress || typeof progress !== "object") return false;
  const state = (progress as Record<string, unknown>).state;
  return state === "accepted" || state === "running";
}

function streaming(task: AgentTaskDetail, actions: TaskAction[]): boolean {
  if (task.state === "running" || task.state === "queued" || task.state === "waiting") return true;
  return actions.some((action) => inFlight(action));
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
  | { at: number; kind: "thought"; id: string; text: string }
  | { at: number; kind: "action"; action: TaskAction };

function timeline(task: AgentTaskDetail, actions: TaskAction[]): TimelineItem[] {
  const items: TimelineItem[] = [];
  let previous = "";
  for (const event of task.activity) {
    const text = thoughtText(event.payload);
    if (!text || text === previous) continue;
    previous = text;
    items.push({ at: event.createdAt.getTime(), id: `thought-${event.id}`, kind: "thought", text });
  }
  for (const action of actions) {
    if (action.operation === "revise_plan") {
      const text = thoughtText(action.result);
      if (text && text !== previous) {
        previous = text;
        items.push({ at: action.createdAt.getTime(), id: action.id, kind: "thought", text });
      }
      continue;
    }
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
    const running = group.some((action) => inFlight(action));
    const failed = latest.state === "failed";
    const summary = summarizeToolResult(latest);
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
      content: chips.length > 0 ? <EffectChips projectId={task.project} refs={chips} /> : undefined,
      detail: summary ? <RefText projectId={task.project} refs={refs} text={summary} /> : undefined,
      id: group[0].id,
      label: labelFor(latest.operation),
      stateLabel: group.length > 1 ? `${group.length}` : undefined,
      status: failed ? "error" : running ? "active" : "done",
      tool: latest.operation,
    });
    group = [];
  };

  for (const item of timeline(task, actions)) {
    if (item.kind === "thought") {
      flush();
      const heading = clip(item.text, 96);
      steps.push({
        content:
          item.text.length > heading.length ? (
            <p className="m-0 text-xs leading-4 text-pretty text-muted-foreground">
              <RefText projectId={task.project} refs={refs} text={item.text} />
            </p>
          ) : undefined,
        id: item.id,
        label: plainRefs(heading, task.project, refs),
        labelNode: <RefText projectId={task.project} refs={refs} text={heading} />,
        status: "done",
      });
      continue;
    }
    const current = group.at(-1);
    if (current && current.operation !== item.action.operation) flush();
    group.push(item.action);
  }
  flush();

  if (live && steps.length > 0) {
    const last = steps.length - 1;
    if (steps[last].status !== "error") steps[last] = { ...steps[last], status: "active" };
  }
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

  return (
    <div className="min-w-0" data-slot="agent-turn" data-state={live ? "live" : "closed"}>
      <ThinkingState
        classNames={{ root: "border border-border/70 bg-transparent p-2" }}
        label={task.name}
        mark="run"
        onOpenChange={setOpen}
        open={open}
        status={live ? "working" : task.state === "succeeded" ? "done" : "error"}
        statusMarks
        steps={steps}
      />
    </div>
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
  const index = indexEntities(family.flatMap((task) => task.actions));
  const refs = [...extractAgentRunRefs(root, family), ...namedRefs(index)];
  const plan = planView(root, family, agentNames(family));
  const turns = family
    .map((task) => ({
      actions: task.actions
        .filter((action) => !QUIET.has(action.operation))
        .sort((left, right) => left.createdAt.getTime() - right.createdAt.getTime()),
      task,
    }))
    .filter(
      (turn) =>
        turn.actions.length > 0 ||
        turn.task.activity.length > 0 ||
        streaming(turn.task, turn.actions)
    );

  if (turns.length === 0 && !plan) return null;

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
      <ol aria-label="Agent activity" className="m-0 flex list-none flex-col gap-3 p-0">
        {turns.map((turn) => (
          <li className="min-w-0" key={turn.task.id}>
            <AgentTurn
              actions={turn.actions}
              index={index}
              live={streaming(turn.task, turn.actions)}
              refs={refs}
              task={turn.task}
            />
          </li>
        ))}
      </ol>
    </div>
  );
}
