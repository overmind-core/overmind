import { Icon } from "@/components/ui/icons";
import type { ExperimentRun, ExperimentRunSummary, ExperimentStep, StageKind } from "@/openapi";

/** The flow document as the API saves it (services/experiments/document.py). */
export interface FlowParameter {
  name: string;
  type: "string" | "number" | "integer" | "boolean" | "object" | "array" | "data" | "model";
  default?: unknown;
  description?: string;
}
export interface FlowNode {
  id: string;
  kind: string;
  title: string;
  settings: Record<string, unknown>;
  inputs: Record<string, string[]>;
  notes: string;
}
export interface FlowDocument {
  parameters: FlowParameter[];
  outputs: { node: string; port: string }[];
  nodes: FlowNode[];
}

export const EMPTY_FLOW: FlowDocument = { nodes: [], outputs: [], parameters: [] };

export const asFlow = (value: unknown): FlowDocument => {
  const flow = (value ?? {}) as Partial<FlowDocument>;
  return {
    nodes: flow.nodes ?? [],
    outputs: flow.outputs ?? [],
    parameters: flow.parameters ?? [],
  };
};

export const binding = (ref: string) => {
  const [node, port] = ref.split(".");
  return { node, port };
};

export const STAGE_ICONS: Record<string, (typeof Icon)[keyof typeof Icon]> = {
  check_data: Icon.eval,
  compare: Icon.diff,
  condition: Icon.gitBranch,
  data: Icon.dataset,
  evaluate: Icon.eval,
  inference: Icon.inference,
  ingest: Icon.download,
  iterate: Icon.refresh,
  join: Icon.gitBranch,
  map: Icon.gitBranch,
  model: Icon.model,
  performance: Icon.inference,
  publish: Icon.server,
  qualify: Icon.eval,
  split: Icon.dataset,
  stop_deployment: Icon.server,
  subflow: Icon.folder,
  suite: Icon.eval,
  system: Icon.terminal,
  trace_dataset: Icon.dataset,
  train: Icon.finetuning,
  transform: Icon.workshop,
  verify_deployment: Icon.eval,
};
export const STAGE_COLORS: Record<string, string> = {
  Control: "text-cat-6",
  Data: "text-cat-2",
  Deployment: "text-cat-5",
  Evaluation: "text-cat-3",
  Inputs: "text-cat-2",
  Models: "text-cat-1",
};

export const PORT_LABELS: Record<string, string> = {
  baseline: "Baseline",
  data: "Dataset",
  development: "Validation",
  final: "Holdout",
  model: "Model",
  scores: "Scores",
  suite: "Benchmark",
  train: "Training",
};
export const portLabel = (port: string) => PORT_LABELS[port] ?? port.replaceAll("_", " ");

/** Upstream outputs an input port may bind to: the same type, from a stage that does not
 *  read this one (a binding never closes a loop). */
export function inputOptions(
  flow: FlowDocument,
  catalog: Map<string, StageKind>,
  nodeId: string,
  port: string
) {
  const node = flow.nodes.find((item) => item.id === nodeId);
  const type = node && catalog.get(node.kind)?.inputs.find((item) => item.name === port)?.type;
  if (!type) return [];
  const downstream = new Set([nodeId]);
  let grew = true;
  while (grew) {
    grew = false;
    for (const item of flow.nodes)
      if (
        !downstream.has(item.id) &&
        Object.values(item.inputs)
          .flat()
          .some((ref) => downstream.has(binding(ref).node))
      ) {
        downstream.add(item.id);
        grew = true;
      }
  }
  return flow.nodes
    .filter((item) => !downstream.has(item.id))
    .flatMap((item) =>
      (catalog.get(item.kind)?.outputs ?? [])
        .filter((output) => output.type === type)
        // Only a Qualify stage reads the final holdout; the API refuses any other reader.
        .filter(
          (output) => !(item.kind === "split" && output.name === "final" && node.kind !== "qualify")
        )
        .map((output) => ({
          label: `${item.title} · ${portLabel(output.name)}`,
          value: `${item.id}.${output.name}`,
        }))
    );
}

/** The flow with one binding of a port replaced, added (empty ``previous``) or removed
 *  (empty ``value``). */
export function bind(
  flow: FlowDocument,
  nodeId: string,
  port: string,
  value: string,
  previous = ""
): FlowDocument {
  return {
    ...flow,
    nodes: flow.nodes.map((node) => {
      if (node.id !== nodeId) return node;
      const held = (node.inputs[port] ?? []).filter((ref) => ref !== previous);
      const next = value && !held.includes(value) ? [...held, value] : held;
      const inputs = { ...node.inputs, [port]: next };
      if (!next.length) delete inputs[port];
      return { ...node, inputs };
    }),
  };
}

/** The flow without a stage and every binding and retained output that names it. */
export function removeNode(flow: FlowDocument, nodeId: string): FlowDocument {
  return {
    ...flow,
    nodes: flow.nodes
      .filter((node) => node.id !== nodeId)
      .map((node) => ({
        ...node,
        inputs: Object.fromEntries(
          Object.entries(node.inputs)
            .map(([port, refs]) => [port, refs.filter((ref) => binding(ref).node !== nodeId)])
            .filter(([, refs]) => refs.length)
        ),
      })),
    outputs: flow.outputs.filter((item) => item.node !== nodeId),
  };
}

/** Each stage's newest attempt in a run. */
export function latestSteps(run: ExperimentRun | undefined) {
  const out = new Map<string, ExperimentStep>();
  for (const step of [...(run?.steps ?? [])].sort((a, b) => a.attempt - b.attempt))
    out.set(step.node, step);
  return out;
}

export function attempts(run: ExperimentRun | undefined, node: string) {
  return run?.steps.filter((step) => step.node === node).length ?? 0;
}

const RUN_LABELS: Record<string, string> = {
  completed: "Complete",
  running: "Executing",
  stopped: "Cancelled",
  stopping: "Stopping",
  unmet: "Incomplete",
};
export const runLabel = (run: Pick<ExperimentRunSummary, "state"> | undefined) =>
  run ? (RUN_LABELS[run.state] ?? run.state) : "Draft";

export const isActive = (run: Pick<ExperimentRunSummary, "state"> | undefined) =>
  run?.state === "running" || run?.state === "stopping";

/** A stage's status as the canvas shows it. */
export type StageStatus = "idle" | "running" | "done" | "error" | "skipped" | "stopped";
export function stageStatus(step: ExperimentStep | undefined): StageStatus {
  switch (step?.state) {
    case "running":
    case "pending":
      return "running";
    case "completed":
      return "done";
    case "failed":
      return "error";
    case "skipped":
      return "skipped";
    case "cancelled":
      return "stopped";
    default:
      return "idle";
  }
}
export const STATUS_TEXT: Record<StageStatus, string> = {
  done: "Done",
  error: "Failed",
  idle: "Draft",
  running: "Running",
  skipped: "Skipped",
  stopped: "Stopped",
};

/** A short id for a new stage of a kind, unique in the flow. */
export function newNodeId(flow: FlowDocument, kind: string) {
  let index = 1;
  while (flow.nodes.some((node) => node.id === `${kind}_${index}`)) index++;
  return `${kind}_${index}`;
}

export interface ScoreCandidate {
  label: string;
  model?: { base_model?: string; finetune?: string; model_id?: string };
  metrics: Record<string, number | null>;
}
export interface Scores {
  source?: { kind: string; id: string; ids?: string[] };
  candidates: ScoreCandidate[];
  baseline?: ScoreCandidate | null;
  comparison?: {
    outcome: "selected" | "baseline" | "tie" | "insufficient_evidence";
    metric: string;
    measured: number;
    unmeasured: number;
    gain?: number;
    selected?: ScoreCandidate | null;
  };
}
export const asScores = (value: unknown): Scores | undefined =>
  value && typeof value === "object" && "candidates" in value ? (value as Scores) : undefined;

export const modelName = (model: ScoreCandidate["model"] | undefined) =>
  model?.model_id ?? model?.base_model ?? (model?.finetune ? "Trained model" : "Model");
