import type { WorkflowGraph, WorkflowStepRun } from "@/components/ai-components/workflow-canvas";
import type { BlockKind, ExperimentBlock, ExperimentDocument, NodeReceipt } from "./document";

export const STAGES = {
  check_data: { detail: "Row contracts and validation", kind: "condition", title: "Data checks" },
  compare: { detail: "Compare candidates and baselines", kind: "condition", title: "Comparison" },
  component: { detail: "Versioned code and named ports", kind: "tool", title: "Component" },
  condition: { detail: "Route from measured evidence", kind: "condition", title: "Condition" },
  data: { detail: "Sources, transformations and splits", kind: "tool", title: "Data Workshop" },
  evaluate: { detail: "Score against the evaluation set", kind: "condition", title: "Evaluation" },
  export_data: { detail: "Retained dataset bytes", kind: "tool", title: "Data export" },
  inference: { detail: "Native requests and responses", kind: "tool", title: "Inference" },
  ingest: { detail: "Provider traces and sync receipt", kind: "tool", title: "Import traces" },
  iterate: { detail: "Bounded experiments and a stop rule", kind: "condition", title: "Iterate" },
  join: { detail: "Collect related results", kind: "tool", title: "Join" },
  map: { detail: "Run a flow across parameter sets", kind: "tool", title: "Map" },
  model: { detail: "Candidates and baselines", kind: "model", title: "Models" },
  performance: {
    detail: "Latency, throughput and cost",
    kind: "tool",
    title: "Serving performance",
  },
  predict: { detail: "Generate model outputs", kind: "tool", title: "Predictions" },
  program: { detail: "Versioned code and runtime", kind: "tool", title: "Training program" },
  publish: { detail: "Qualified model and serving", kind: "handoff", title: "Deployment" },
  qualify: { detail: "Sealed acceptance checks", kind: "condition", title: "Qualification" },
  research: {
    detail: "Hypotheses, implementations and evidence",
    kind: "handoff",
    title: "Research",
  },
  stop_deployment: { detail: "Deployment retirement", kind: "handoff", title: "Stop deployment" },
  subflow: { detail: "Pinned reusable flow", kind: "tool", title: "Subflow" },
  suite: { detail: "Frozen benchmark tests", kind: "condition", title: "Benchmark suite" },
  trace_dataset: { detail: "Immutable trace dataset", kind: "tool", title: "Trace dataset" },
  train: { detail: "Recipes, trials and checkpoints", kind: "model", title: "Training" },
  validate: { detail: "Validate connected artifacts", kind: "condition", title: "Validation" },
  verify_deployment: {
    detail: "Response-contract checks",
    kind: "condition",
    title: "Deployment checks",
  },
} as const;
export type StageKind = keyof typeof STAGES;
export const stageOf = (kind: BlockKind): StageKind =>
  kind === "transform" || kind === "split" ? "data" : kind;

export function stageMembers(document: ExperimentDocument, stage: string) {
  return document.nodes.filter((node) => stageOf(node.kind) === stage);
}

export function currentReceipt(node: ExperimentBlock, receipts: NodeReceipt[]) {
  return receipts.filter((receipt) => receipt.node === node.id && receipt.current).at(-1);
}

export function stageRun(
  nodes: ExperimentBlock[],
  receipts: NodeReceipt[]
): WorkflowStepRun | undefined {
  const latest = nodes.map((node) => currentReceipt(node, receipts));
  const running = latest.find(
    (receipt) =>
      receipt &&
      ["accepted", "running", "waiting", "pending", "preparing", "awaiting_output"].includes(
        receipt.state
      )
  );
  if (running) return { status: "running" };
  if (latest.some((receipt) => receipt?.state === "failed")) return { status: "error" };
  if (latest.some((receipt) => receipt && ["cancelled", "interrupted"].includes(receipt.state)))
    return { label: "Cancelled", status: "skipped" };
  if (
    latest.length &&
    latest.every((receipt) => receipt && ["completed", "succeeded"].includes(receipt.state))
  )
    return { status: "done" };
  return undefined;
}

// The overview is a projection. Execution identities and internal edges stay in the document.
export function stageGraph(document: ExperimentDocument): WorkflowGraph {
  const groups = Object.keys(STAGES).filter(
    (stage) => stageMembers(document, stage).length
  ) as StageKind[];
  const byId = new Map(document.nodes.map((node) => [node.id, stageOf(node.kind)]));
  const edges = new Map<string, WorkflowGraph["edges"][number]>();
  for (const edge of document.edges) {
    const source = byId.get(edge.source),
      target = byId.get(edge.target);
    if (!source || !target || source === target) continue;
    const id = `${source}:${target}`;
    edges.set(id, { id, source, target });
  }
  return {
    edges: [...edges.values()],
    steps: groups.map((id) => ({
      id,
      ...STAGES[id],
      group: id === "data",
      inputs: [...edges.values()].some((edge) => edge.target === id) ? [{ id: "in" }] : [],
      outputs: [...edges.values()].some((edge) => edge.source === id) ? [{ id: "out" }] : [],
    })),
  };
}
