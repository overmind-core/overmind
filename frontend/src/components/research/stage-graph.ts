import type { WorkflowGraph, WorkflowStepRun } from "@/components/ai-components/workflow-canvas";
import { blockPorts } from "./canvas-document";
import type { BlockKind, ExperimentBlock, ExperimentDocument, NodeReceipt } from "./document";
import { isWorkshopStep } from "./workshop-graph";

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
  map: { detail: "Shared recipe and explicit candidates", kind: "tool", title: "Variants" },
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

export const isBenchmark = (node: Pick<ExperimentBlock, "kind">) =>
  node.kind === "evaluate" || node.kind === "qualify";

function benchmarkGroups(document: ExperimentDocument) {
  const groups: ExperimentBlock[][] = [];
  const outgoing = new Map<string, string[]>();
  for (const edge of document.edges)
    outgoing.set(edge.source, [...(outgoing.get(edge.source) ?? []), edge.target]);
  const canCombine = (nodes: ExperimentBlock[]) => {
    const members = new Set(nodes.map((node) => node.id));
    const queue = nodes
      .flatMap((node) => outgoing.get(node.id) ?? [])
      .filter((id) => !members.has(id));
    const visited = new Set<string>();
    // Contracting a path through another step would create a false dependency cycle.
    for (let index = 0; index < queue.length; index++) {
      const id = queue[index];
      if (members.has(id)) return false;
      if (visited.has(id)) continue;
      visited.add(id);
      queue.push(...(outgoing.get(id) ?? []));
    }
    return true;
  };
  for (const node of document.nodes.filter(isBenchmark)) {
    const group = groups.find((group) => canCombine([...group, node]));
    if (group) group.push(node);
    else groups.push([node]);
  }
  return groups;
}

export function stageMembers(document: ExperimentDocument, stage: string) {
  return (
    benchmarkGroups(document).find((group) => group[0].id === stage) ??
    document.nodes.filter((node) => node.id === stage)
  );
}

export function currentReceipt(node: Pick<ExperimentBlock, "id">, receipts: NodeReceipt[]) {
  return receipts.filter((receipt) => receipt.node === node.id && receipt.current).at(-1);
}

export function stageRun(
  nodes: ExperimentBlock[],
  receipts: NodeReceipt[]
): WorkflowStepRun | undefined {
  const latest = nodes.map((node) => currentReceipt(node, receipts));
  if (nodes.some(isBenchmark) && !latest.some(Boolean)) return { label: "", status: "idle" };
  const running = latest.find(
    (receipt) =>
      receipt &&
      ["accepted", "running", "waiting", "preparing", "awaiting_output"].includes(receipt.state)
  );
  if (running) return { status: "running" };
  if (latest.some((receipt) => receipt?.state === "failed")) return { status: "error" };
  if (latest.some((receipt) => receipt && ["cancelled", "interrupted"].includes(receipt.state)))
    return { label: "Cancelled", status: "skipped" };
  if (latest.some((receipt) => receipt?.state === "pending"))
    return { label: "Waiting", status: "idle" };
  if (
    latest.length &&
    latest.every((receipt) => receipt && ["completed", "succeeded"].includes(receipt.state))
  )
    return { status: "done" };
  return undefined;
}

export function stageGraph(document: ExperimentDocument): WorkflowGraph {
  const dataNodes = new Set(
    document.nodes.filter((node) => isWorkshopStep(node.kind)).map((node) => node.id)
  );
  const consumedData = new Set(
    document.edges
      .filter((edge) => dataNodes.has(edge.source) && !dataNodes.has(edge.target))
      .map((edge) => edge.source)
  );
  const visibleData = consumedData.size
    ? consumedData
    : new Set(
        document.nodes
          .filter(
            (node) =>
              dataNodes.has(node.id) && !document.edges.some((edge) => edge.source === node.id)
          )
          .map((node) => node.id)
      );
  const visible = (id: string) => !dataNodes.has(id) || visibleData.has(id);
  const groups = benchmarkGroups(document);
  const owner = new Map(groups.flatMap((group) => group.map((node) => [node.id, group[0].id])));
  const members = new Map(groups.map((group) => [group[0].id, group]));
  const port = (id: string, name: string) =>
    (members.get(owner.get(id) ?? id)?.length ?? 0) > 1 ? `${id}:${name}` : name;
  const edges = document.edges
    .filter((edge) => visible(edge.source) && visible(edge.target))
    .filter((edge) => !owner.has(edge.source) || owner.get(edge.source) !== owner.get(edge.target))
    .map((edge) => ({
      id: `${edge.source}:${edge.output}->${edge.target}:${edge.input}`,
      source: owner.get(edge.source) ?? edge.source,
      sourcePort: port(edge.source, edge.output),
      target: owner.get(edge.target) ?? edge.target,
      targetPort:
        (members.get(owner.get(edge.target) ?? edge.target)?.length ?? 0) > 1
          ? `${edge.input}:${edge.source}:${edge.output}`
          : edge.input,
    }));
  const uniqueEdges = [
    ...new Map(
      edges.map((edge) => [
        JSON.stringify([edge.source, edge.sourcePort, edge.target, edge.targetPort]),
        edge,
      ])
    ).values(),
  ];
  return {
    edges: uniqueEdges,
    steps: document.nodes
      .filter((node) => visible(node.id))
      .filter((node) => !owner.has(node.id) || owner.get(node.id) === node.id)
      .map((node) => ({
        ...STAGES[stageOf(node.kind)],
        asset: ["data", "model", "suite", "program"].includes(node.kind),
        detail:
          node.kind === "data"
            ? "Dataset"
            : node.kind === "split"
              ? "Partition"
              : STAGES[stageOf(node.kind)].title,
        group: isWorkshopStep(node.kind) || node.kind === "map",
        id: node.id,
        inputs: isWorkshopStep(node.kind)
          ? []
          : (members.get(node.id)?.length ?? 0) > 1
            ? [
                ...new Map(
                  uniqueEdges
                    .filter((edge) => edge.target === node.id)
                    .map((edge) => [
                      edge.targetPort,
                      { id: edge.targetPort, label: edge.targetPort.split(":")[0] },
                    ])
                ).values(),
              ]
            : Object.keys(blockPorts(node, "inputs")).map((id) => ({ id, label: id })),
        outputs: (members.get(node.id) ?? [node]).flatMap((member) =>
          Object.keys(blockPorts(member, "outputs")).map((id) => ({
            id: port(member.id, id),
            label: id,
          }))
        ),
        portLabels: node.kind === "condition",
        title: isBenchmark(node) ? "Benchmarks" : node.title,
        unframed: isWorkshopStep(node.kind),
        ...(isBenchmark(node) ? { detail: undefined } : {}),
      })),
  };
}
