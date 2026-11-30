import type { ExperimentBlock, ExperimentDocument } from "./document";
import { evaluationContext, modelCandidates } from "./node-overview-data";

export interface BenchmarkRow {
  key: string;
  nodes: string[];
  candidate?: ReturnType<typeof modelCandidates>[number];
  suite: { title: string; id?: string };
  dataset: { title: string; node?: string; partition?: string };
}

export function benchmarkRows(document: ExperimentDocument, nodes: ExperimentBlock[]) {
  const rows = new Map<string, BenchmarkRow>();
  for (const node of nodes) {
    const settings = { ...node.operation?.arguments, ...node.config };
    const context = evaluationContext(document, node.id);
    const modelInput = document.edges.find(
      (edge) => edge.target === node.id && edge.input === "model"
    );
    const training = document.nodes.find((item) => item.id === modelInput?.source);
    const trainingSettings = {
      ...(training?.operation?.arguments.arguments as Record<string, unknown> | undefined),
      ...training?.config,
    };
    const generation =
      settings.generation ?? (node.kind === "qualify" ? trainingSettings.qualification : undefined);
    const kind =
      generation && typeof generation === "object" && "kind" in generation
        ? generation.kind
        : undefined;
    const suiteEdge = document.edges.find(
      (edge) => edge.target === node.id && edge.input === "suite"
    );
    const suiteNode = document.nodes.find((item) => item.id === suiteEdge?.source);
    const suiteId = settings.evaluation_set_id ?? settings.eval_set_id;
    const suite = {
      id: typeof suiteId === "string" ? suiteId : undefined,
      title:
        suiteNode?.title ??
        (typeof suiteId === "string" ? "Evaluation set" : context.evaluation) ??
        (kind === "rouge"
          ? "ROUGE"
          : kind === "tool_calls"
            ? "Tool-use benchmarks"
            : node.operation?.tool === "benchmark"
              ? "Decision benchmarks"
              : node.kind === "qualify"
                ? "Qualification checks"
                : "Not specified"),
    };
    const candidates = modelCandidates(document, node.id);
    for (const candidate of candidates.length ? candidates : [undefined]) {
      for (const data of context.datasets.length ? context.datasets : [undefined]) {
        const input = document.nodes.find((item) => item.id === data?.id);
        const splitSource =
          input?.kind === "split"
            ? document.edges.find((edge) => edge.target === input.id && edge.input === "data")
            : undefined;
        const source = document.nodes.find((item) => item.id === splitSource?.source);
        const dataset = {
          node: data?.id,
          partition: data?.partition,
          title: source?.title ?? data?.title ?? "Not specified",
        };
        const key = JSON.stringify([
          candidate?.kind,
          candidate?.kind === "trained"
            ? (candidate.job ?? candidate.nodeId ?? candidate.id)
            : (candidate?.model ?? candidate?.id),
          suite.id ?? suiteNode?.id ?? suite.title,
          generation,
          settings.inference,
          settings.metrics,
          settings.method,
          data?.id,
          data?.partition,
          settings.phase ?? (node.kind === "qualify" ? "final" : "development"),
        ]);
        const existing = rows.get(key);
        if (existing) existing.nodes.push(node.id);
        else rows.set(key, { candidate, dataset, key, nodes: [node.id], suite });
      }
    }
  }
  return [...rows.values()];
}
