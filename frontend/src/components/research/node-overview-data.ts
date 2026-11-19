import type { EditorBlock } from "./canvas-document";
import type { ExperimentDocument, NodeReceipt } from "./document";
import { objectValue } from "./node-summary";

const label = (key: string) =>
  ({
    batch_size: "Batch size",
    context_length: "Context",
    learning_rate: "Learning rate",
    lora_r: "LoRA rank",
    lr: "Learning rate",
    max_steps: "Steps",
    max_tokens: "Max tokens",
    method: "Method",
    metrics: "Metrics",
    n_epochs: "Epochs",
    num_train_epochs: "Epochs",
    seed: "Seed",
    temperature: "Temperature",
    warmup_ratio: "Warmup",
  })[key] ?? key.replaceAll("_", " ");
const scalar = (value: unknown): value is string | number | boolean =>
  ["string", "number", "boolean"].includes(typeof value);
export function nodeFacts(block: EditorBlock): [string, string][] {
  const config = objectValue(block.parameters),
    args = objectValue(block.arguments);
  const recipe = { ...args, ...config };
  const keys: Record<string, string[]> = {
    check_data: ["minimum_rows"],
    compare: ["metrics", "selection_metric", "direction", "method"],
    evaluate: ["method", "metrics", "judge", "threshold"],
    export_data: ["format"],
    inference: ["max_tokens", "enable_thinking"],
    ingest: ["connector", "max_pages"],
    model: ["quantization", "context_length", "precision", "revision"],
    performance: ["sample_size", "repetitions", "concurrency", "questions_per_request"],
    predict: ["temperature", "max_tokens", "batch_size", "seed"],
    publish: ["execution_seconds", "ttl_seconds", "max_requests"],
    trace_dataset: ["name", "intent"],
    train: [
      "method",
      "n_epochs",
      "num_train_epochs",
      "max_steps",
      "learning_rate",
      "lr",
      "batch_size",
      "context_length",
      "lora_r",
      "warmup_ratio",
      "weight_decay",
      "feature_columns",
    ],
  };
  const values = { ...recipe };
  for (const key of [
    "hyperparameters",
    "training",
    "recipe",
    "parameters",
    "config",
    "kwargs",
    "arguments",
    "workload",
  ])
    if (recipe[key] && typeof recipe[key] === "object" && !Array.isArray(recipe[key]))
      Object.assign(values, recipe[key]);
  return (keys[block.kind] ?? [])
    .flatMap((key): [string, string][] => {
      const value = values[key];
      if (key === "feature_columns" && Array.isArray(value))
        return [["Features", String(value.length)]];
      if (Array.isArray(value) && value.every(scalar)) return [[label(key), value.join(", ")]];
      return scalar(value) ? [[label(key), String(value)]] : [];
    })
    .slice(0, 8);
}

export function nodeInputs(document: ExperimentDocument, id: string) {
  return document.edges
    .filter((edge) => edge.target === id)
    .map((edge) => ({
      id: edge.source,
      output: edge.output,
      port: edge.input,
      title: document.nodes.find((node) => node.id === edge.source)?.title ?? edge.source,
    }));
}
export function modelCandidates(document: ExperimentDocument, id: string) {
  const visit = (
    key: string,
    seen: Set<string>
  ): { id: string; title: string; model?: string }[] => {
    if (seen.has(key)) return [];
    const next = new Set(seen).add(key);
    const node = document.nodes.find((item) => item.id === key);
    if (!node) return [];
    const incoming = document.edges.filter((edge) => edge.target === key);
    const modelEdges = incoming.filter((edge) => edge.input === "model");
    const parents = (
      modelEdges.length
        ? modelEdges
        : incoming.filter((edge) => ["predictions", "scores", "baseline"].includes(edge.input))
    ).flatMap((edge) => visit(edge.source, next));
    const selection = node.config.model;
    const own =
      typeof selection === "string"
        ? selection
        : selection &&
            typeof selection === "object" &&
            "model" in selection &&
            typeof selection.model === "string"
          ? selection.model
          : undefined;
    if (node.kind === "model" || node.kind === "train")
      return [{ id: node.id, model: own ?? parents[0]?.model, title: node.title }];
    if (own) return [{ id: node.id, model: own, title: node.title }];
    return parents;
  };
  return [...new Map(visit(id, new Set()).map((model) => [model.id, model])).values()];
}
export function nodeModels(document: ExperimentDocument, id: string): string[] {
  return [
    ...new Set(
      modelCandidates(document, id).flatMap((candidate) =>
        candidate.model ? [candidate.model] : []
      )
    ),
  ];
}
export function evaluationGroups(document: ExperimentDocument) {
  const groups = new Map<
    string,
    { candidates: ReturnType<typeof modelCandidates>; nodes: ExperimentDocument["nodes"] }
  >();
  for (const node of document.nodes.filter((node) => node.kind === "evaluate")) {
    const candidates = modelCandidates(document, node.id);
    const key = candidates.length
      ? candidates
          .map((candidate) => candidate.id)
          .sort()
          .join(":")
      : node.id;
    const group = groups.get(key) ?? { candidates, nodes: [] };
    group.nodes.push(node);
    groups.set(key, group);
  }
  return [...groups.entries()].map(([id, group]) => ({ id, ...group }));
}
export function evaluationContext(document: ExperimentDocument, id: string) {
  const node = document.nodes.find((node) => node.id === id);
  const settings = { ...node?.operation?.arguments, ...node?.config };
  const dataEdges = (target: string) =>
    document.edges.filter((edge) => edge.target === target && edge.input === "data");
  let edges = dataEdges(id);
  if (!edges.length)
    edges = document.edges
      .filter((edge) => edge.target === id && edge.input === "predictions")
      .flatMap((edge) => dataEdges(edge.source));
  const datasets = edges.map((edge) => ({
    id: edge.source,
    partition: edge.output,
    title: document.nodes.find((node) => node.id === edge.source)?.title ?? edge.source,
  }));
  const evaluation =
    settings.evaluation_set ??
    settings.eval_set ??
    settings.evaluation_set_id ??
    settings.eval_set_id;
  return { datasets, evaluation: typeof evaluation === "string" ? evaluation : undefined };
}
export function outputFacts(receipt?: NodeReceipt): [string, string][] {
  if (!receipt?.current) return [];
  const facts: [string, string][] = [];
  for (const [port, output] of Object.entries(receipt.outputs)) {
    for (const [key, value] of Object.entries(output)) {
      if (
        [
          "accuracy",
          "loss",
          "score",
          "f1",
          "auc",
          "perplexity",
          "latency_ms",
          "endpoint",
          "status",
        ].includes(key) &&
        scalar(value)
      )
        facts.push([label(key), String(value)]);
      if (key === "metrics" && value && typeof value === "object" && !Array.isArray(value))
        for (const [name, metric] of Object.entries(value))
          if (typeof metric === "number") facts.push([label(name), String(metric)]);
    }
    if (output.checkpoint?.step != null)
      facts.push(["Checkpoint", `Step ${output.checkpoint.step}`]);
    if (output.selected && typeof output.selected === "object" && "value" in output.selected) {
      const value = output.selected.value;
      if (typeof value === "number" && Number.isFinite(value))
        facts.push([
          "Selected score",
          value.toLocaleString(undefined, { maximumFractionDigits: 4 }),
        ]);
    }
    if (Array.isArray(output.reports) && output.reports.length)
      facts.push(["Results", String(output.reports.length)]);
    if (!facts.length && output.artifact) facts.push([port, "Artifact retained"]);
  }
  return facts.slice(0, 8);
}
