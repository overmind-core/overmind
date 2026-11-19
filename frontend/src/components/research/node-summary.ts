import type { EditorBlock } from "./canvas-document";
import type { NodeReceipt } from "./document";

export function objectValue(text: string): Record<string, unknown> {
  try {
    const value = JSON.parse(text);
    return value && typeof value === "object" && !Array.isArray(value) ? value : {};
  } catch {
    return {};
  }
}

export function nodeSummary(block: EditorBlock, receipt?: NodeReceipt) {
  const config = objectValue(block.parameters);
  if (block.kind === "data")
    return config.version != null ? `Dataset · version ${config.version}` : "Pinned dataset";
  if (block.kind === "model")
    return typeof config.model === "string" ? config.model : "No model selected";
  if (block.kind === "program") {
    const manifest = config.manifest;
    return manifest && typeof manifest === "object" && "entrypoint" in manifest
      ? String(manifest.entrypoint)
      : "No training program selected";
  }
  if (receipt && receipt.current !== false) {
    const outputs = receipt.outputs ?? {};
    if (block.kind === "split" && Object.keys(outputs).length)
      return ["train", "development", "final"]
        .filter((role) => outputs[role])
        .map((role) => (outputs[role].sealed ? `${role} · sealed` : role))
        .join(" / ");
    const model = outputs.model;
    if (block.kind === "train" && model)
      return `${model.model ?? "Model"}${model.checkpoint?.step != null ? ` · checkpoint ${model.checkpoint.step}` : " · retained"}`;
    if (Object.keys(outputs).length)
      return (
        (
          {
            compare: "Comparison retained",
            evaluate: "Evaluation retained",
            predict: "Predictions retained",
            publish: "Deployment verified",
            transform: "Transformed data retained",
          } as Record<string, string>
        )[block.kind] ?? "Output retained"
      );
    if (receipt.state === "failed") return "Execution failed · inspect evidence";
    if (receipt.state === "awaiting_output") return "Execution finished · output not retained";
  }
  return (
    {
      compare: "Compare measured results",
      evaluate: "Model evaluation",
      predict: "Model predictions",
      publish: "Model deployment",
      split: "Train / development / final split",
      train: "Model training",
      transform: block.tool === "workspace" ? "Python transformation" : "Data transformation",
    } as Record<string, string>
  )[block.kind];
}
