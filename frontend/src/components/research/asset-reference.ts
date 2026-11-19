import type { AssetReference } from "./asset-chip";
import type { ExperimentDocument, NodeReceipt } from "./document";
import { currentReceipt } from "./stage-graph";

export function nodeAsset(
  document: ExperimentDocument,
  receipts: NodeReceipt[],
  id: string,
  port?: string
): AssetReference | undefined {
  const node = document.nodes.find((node) => node.id === id);
  if (!node) return;
  const receipt = currentReceipt(node, receipts);
  const output =
    receipt?.outputs[
      port ??
        (node.kind === "publish"
          ? "deployment"
          : node.kind === "evaluate" || node.kind === "compare"
            ? "scores"
            : node.kind === "model" || node.kind === "train"
              ? "model"
              : "data")
    ];
  const value = output ?? (node.kind === "data" ? node.config : undefined);
  if (!value) return;
  if (typeof value.dataset === "string")
    return {
      cellId: typeof value.cell === "string" ? value.cell : undefined,
      id: value.dataset,
      kind: "dataset",
    };
  if (typeof value.deployment === "string") return { id: value.deployment, kind: "model" };
  if (typeof value.evaluation === "string")
    return { evaluationFormat: "decision", id: value.evaluation, kind: "evalRun" };
  if (typeof value.job === "string") return { id: value.job, kind: "job" };
}
