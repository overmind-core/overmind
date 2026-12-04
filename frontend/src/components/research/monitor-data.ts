import type { MonitorWorker } from "@/components/ai-components/swarm-roster";
import type { ExperimentMonitorAgent, TrainingExecution } from "@/openapi";
import { type ExperimentRecord, type ExperimentRun, runLabel } from "./document";
import { record, trainingHistory } from "./training-history-data";

export const text = (value: unknown) => (typeof value === "string" ? value : "");
export const objects = (value: unknown) => (Array.isArray(value) ? value.map(record) : []);
export interface MonitorEvent {
  id: string;
  title: string;
  at: string | Date;
  actor: string;
  state?: string;
  reason?: string;
  details?: string[];
  evidence?: string[];
  node?: string;
  run?: string;
}
export interface CampaignBinding {
  id: string;
  node: string;
  title: string;
  run: string;
}

export function campaignBindings(run?: ExperimentRun): CampaignBinding[] {
  if (!run) return [];
  const receipts = [...run.nodes, ...(run.scopes ?? []).flatMap((scope) => scope.nodes)];
  const seen = new Set<string>();
  return receipts.flatMap((receipt) => {
    if (receipt.tool !== "training") return [];
    const model = receipt.outputs.model;
    const id = text(model?.campaign) || text(record(receipt.result).id);
    if (!id || seen.has(id)) return [];
    seen.add(id);
    const block =
      run.document?.nodes.find((node) => node.id === receipt.node) ??
      run.scopes?.flatMap((scope) => scope.document.nodes).find((node) => node.id === receipt.node);
    return [{ id, node: receipt.node, run: run.id, title: block?.title || "Training" }];
  });
}

export function operatorWorkers(agents: ExperimentMonitorAgent[]): MonitorWorker[] {
  return agents
    .filter((agent) => agent.active)
    .map((agent) => {
      const activity = record(agent.activity);
      const state: MonitorWorker["state"] = ["failed", "blocked"].includes(agent.state)
        ? "failed"
        : agent.state === "running"
          ? "working"
          : agent.state === "waiting"
            ? "waiting"
            : "idle";
      return {
        activity:
          state === "waiting"
            ? "Waiting for a run event"
            : state === "idle"
              ? "Ready for the next event"
              : text(activity.summary) || "Inspecting the experiment",
        detail: text(activity.reason) || text(activity.summary),
        historyActor: agent.assignment,
        id: agent.id,
        name: agent.role === "operator" ? "Experiment operator" : `${agent.role} agent`,
        role: "Flow supervision",
        state,
      };
    });
}

export function campaignWorker(
  binding: CampaignBinding,
  campaign: Record<string, unknown>
): MonitorWorker {
  const decision = record(campaign.latest_decision);
  const result = record(decision.result);
  const state: MonitorWorker["state"] = ["selected", "completed"].includes(text(campaign.state))
    ? "done"
    : ["failed", "blocked", "exhausted", "cancelled"].includes(text(campaign.state))
      ? "failed"
      : decision.state === "running"
        ? "working"
        : "waiting";
  return {
    activity:
      state === "done"
        ? "Checkpoint selected and verified"
        : state === "failed"
          ? "Training needs attention"
          : state === "working"
            ? "Reviewing training evidence"
            : "Waiting for training measurements",
    detail: text(result.rationale) || text(decision.error),
    id: binding.id,
    name: "Training monitor",
    role: binding.title,
    state,
  };
}

const actionNames: Record<string, string> = {
  conclude: "Reviewed intervention",
  control: "Requested training correction",
  diagnose: "Investigated training",
  finish: "Selected training result",
  inspect: "Inspected evidence",
  recommend: "Recommend next action",
  repair: "Repair training",
  trial: "Start training trial",
};
export function campaignEvents(
  binding: CampaignBinding,
  campaign: Record<string, unknown>,
  executions: TrainingExecution[]
): MonitorEvent[] {
  const decisions = objects(campaign.decisions).filter(
    (decision) => record(decision.result).action !== "wait"
  );
  const events: MonitorEvent[] = decisions.map((decision) => {
    const result = record(decision.result);
    return {
      actor: binding.id,
      at: text(decision.completed_at) || text(decision.created_at),
      details: [
        text(record(result.hypothesis).question),
        text(record(result.conclusion).summary),
      ].filter(Boolean),
      id: `decision:${text(decision.id)}`,
      node: binding.node,
      reason: text(result.rationale) || text(decision.error),
      run: binding.run,
      state: text(decision.state),
      title: `${actionNames[text(result.action)] || "Reviewed training"} on ${binding.title}`,
    };
  });
  for (const job of new Set(executions.map((execution) => execution.job))) {
    for (const entry of trainingHistory(job, executions)) {
      const control = executions
        .flatMap((execution) => execution.controls)
        .find((control) => `control:${control.id}` === entry.id);
      const verification = record(control?.verification);
      const args = record(control?.arguments);
      const evidence = [
        typeof args.value === "number" ? `Set to ${args.value}` : "",
        typeof verification.before === "number" && typeof verification.after === "number"
          ? `${text(verification.metric) || "Measured value"}: ${Number(verification.before.toPrecision(4))} → ${Number(verification.after.toPrecision(4))}`
          : "",
        text(verification.outcome) ? `Observed ${text(verification.outcome)}` : "",
      ].filter(Boolean);
      events.push({
        actor: binding.id,
        at: entry.createdAt,
        details: entry.details.filter(
          (detail) =>
            !detail.startsWith("value:") &&
            !detail.startsWith("Verification:") &&
            !detail.includes(" → ")
        ),
        evidence,
        id: entry.id,
        node: binding.node,
        reason: entry.reason,
        run: binding.run,
        state: entry.state,
        title: `${control?.state === "applied" ? entry.title.replace(/^Change /, "Changed ") : `${entry.title} · ${entry.state}`} on ${binding.title}`,
      });
    }
  }
  return events;
}

export function flowEvents(experiment: ExperimentRecord, run?: ExperimentRun): MonitorEvent[] {
  if (!run) return [];
  const document =
    run.document ?? experiment.revisions.find((r) => r.number === run.current_revision)?.document;
  const label = (node: string) => document?.nodes.find((n) => n.id === node)?.title || node;
  return [
    {
      actor: "Flow",
      at: run.created_at,
      id: `run:${run.id}`,
      run: run.id,
      title: `Run started · v${run.current_revision}`,
    },
    ...run.nodes
      .filter((node) => node.completed_at)
      .map(
        (node): MonitorEvent => ({
          actor: "Flow",
          at: node.completed_at!,
          details: [
            ...(node.reused_from
              ? [`Reused from run ${node.reused_from.run}, step ${node.reused_from.node}`]
              : []),
            ...Object.entries(node.outputs).map(([port, output]) => {
              const checkpoint = record(output.checkpoint);
              return `${port}: ${output.kind}${output.model ? ` · ${output.model}` : ""}${checkpoint.step != null ? ` · checkpoint step ${checkpoint.step}` : ""}${typeof output.fingerprint === "string" ? ` · ${output.fingerprint}` : ""}`;
            }),
          ],
          id: `node:${run.id}:${node.node}:${node.action}`,
          node: node.node,
          run: run.id,
          state: node.state,
          title: `${label(node.node)} · ${node.state}`,
        })
      ),
    ...(run.completed_at
      ? [
          {
            actor: "Flow",
            at: run.completed_at,
            id: `complete:${run.id}`,
            reason: text(run.result.summary),
            run: run.id,
            state: run.state,
            title: `Run ${runLabel(run).toLowerCase()}`,
          },
        ]
      : []),
  ];
}
