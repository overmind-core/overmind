import type { MonitorWorker } from "@/components/ai-components/swarm-roster";
import { isTerminalFinetuningStatus } from "@/lib/running-jobs";
import type { ExperimentMonitorAgent, TrainingAgent, TrainingCampaign } from "@/openapi";
import { type ExperimentRecord, type ExperimentRun, runLabel } from "./document";
import { record, trainingHistory } from "./training-history-data";

export const text = (value: unknown) => (typeof value === "string" ? value : "");
export const objects = (value: unknown) => (Array.isArray(value) ? value.map(record) : []);
export interface MonitorEvent {
  assessment?: { label: string; tone: "done" | "neutral" | "warn" | "error" };
  id: string;
  title: string;
  at: string | Date;
  actor: string;
  state?: string;
  reason?: string;
  details?: string[];
  comparisonLabel?: string;
  metrics?: {
    id: string;
    label: string;
    current: string;
    previous?: string;
    tone?: "success" | "error" | "neutral";
  }[];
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
    const id = text(model?.campaign) || text(record(record(receipt.result).campaign).id);
    if (!id || seen.has(id)) return [];
    seen.add(id);
    const block =
      run.document?.nodes.find((node) => node.id === receipt.node) ??
      run.scopes?.flatMap((scope) => scope.document.nodes).find((node) => node.id === receipt.node);
    return [{ id, node: receipt.node, run: run.id, title: block?.title || "Training" }];
  });
}

export function operatorWorkers(agents: ExperimentMonitorAgent[]): MonitorWorker[] {
  return agents.map((agent) => {
    const activity = record(agent.activity);
    const state: MonitorWorker["state"] = ["failed", "blocked"].includes(agent.state)
      ? "failed"
      : !agent.active || agent.state === "completed"
        ? "done"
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
            : state === "done"
              ? text(activity.summary) || "Experiment complete"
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
  campaign: TrainingCampaign
): MonitorWorker {
  const latest = campaign.trials.at(-1);
  const state: MonitorWorker["state"] =
    campaign.state === "completed"
      ? "done"
      : ["failed", "cancelled"].includes(campaign.state)
        ? "failed"
        : latest && !isTerminalFinetuningStatus(latest.status)
          ? "working"
          : "waiting";
  return {
    activity:
      state === "done"
        ? campaign.selectedJob
          ? "Best run kept"
          : "Training finished"
        : state === "failed"
          ? "Training needs attention"
          : state === "working"
            ? `Training run ${latest?.index} of up to ${campaign.maxTrials}`
            : "Planning the next run",
    detail: campaign.summary || latest?.reason || "",
    id: binding.id,
    name: "Training agent",
    role: binding.title,
    state,
  };
}

/** A campaign's runs and its training agents' reviews and changes, as monitor events. */
export function campaignEvents(
  binding: CampaignBinding,
  campaign: TrainingCampaign,
  runs: { job: string; createdAt?: Date; agent?: TrainingAgent }[]
): MonitorEvent[] {
  const events: MonitorEvent[] = [];
  for (const trial of campaign.trials) {
    const run = runs.find((item) => item.job === trial.job);
    const recipe = record(trial.recipe);
    if (run?.createdAt)
      events.push({
        actor: binding.id,
        at: run.createdAt,
        details: [
          typeof recipe.learning_rate === "number" ? `Learning rate ${recipe.learning_rate}` : "",
          typeof recipe.epochs === "number" ? `${recipe.epochs} epochs` : "",
        ].filter(Boolean),
        evidence:
          trial.bestDevelopmentLoss == null
            ? []
            : [`Best development loss ${Number(trial.bestDevelopmentLoss.toPrecision(4))}`],
        id: `trial:${binding.id}:${trial.index}`,
        node: binding.node,
        reason: trial.reason,
        run: binding.run,
        state: trial.status,
        title: `Start training run ${trial.index} on ${binding.title}`,
      });
    for (const entry of trainingHistory(run?.agent)) {
      events.push({
        actor: binding.id,
        at: entry.createdAt,
        details: entry.details,
        id: `${entry.id}:${trial.job}`,
        node: binding.node,
        reason: entry.reason,
        run: binding.run,
        state: entry.state,
        title: `${entry.title} · run ${trial.index} on ${binding.title}`,
      });
    }
  }
  if (campaign.completedAt)
    events.push({
      actor: binding.id,
      at: campaign.completedAt,
      details: [],
      id: `campaign:${binding.id}`,
      node: binding.node,
      reason: campaign.summary,
      run: binding.run,
      state: campaign.state,
      title: `${campaign.selectedJob ? "Kept the best run" : "Finished training"} on ${binding.title}`,
    });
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
