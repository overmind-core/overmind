import { Badge } from "@/components/ui/badge";
import { StatusBadge } from "@/lib/job-status";
import { AssetChip, FactChips } from "./asset-chip";
import { nodeAsset } from "./asset-reference";
import type { EditorBlock } from "./canvas-document";
import type { ExperimentDocument, NodeReceipt } from "./document";
import { modelCandidates, nodeFacts, nodeInputs, outputFacts } from "./node-overview-data";
import { TrainingRecipe } from "./training-recipe";

export function NodeOverview({
  block,
  document,
  receipt,
  receipts,
  attempts,
  open,
  onToggle,
  onSelect,
  projectId,
}: {
  block: EditorBlock;
  document: ExperimentDocument;
  receipt?: NodeReceipt;
  receipts: NodeReceipt[];
  attempts: number;
  open: boolean;
  onToggle: () => void;
  onSelect: (id: string) => void;
  projectId: string;
}) {
  const models = modelCandidates(document, block.id);
  const inputs = nodeInputs(document, block.id).filter((input) => input.port !== "model");
  const results = outputFacts(receipt).filter(([, value]) => value !== "Artifact retained");
  const output = receipt?.current ? receipt.outputs.model : undefined;
  return (
    <div className="nodrag nopan space-y-2">
      <div className="flex min-w-0 items-center justify-between gap-2">
        <div className="min-w-0 flex-1">
          <AssetChip
            icon="settings"
            label={open ? "Close settings" : "Edit"}
            onClick={onToggle}
            projectId={projectId}
            value={block.title}
          />
        </div>
        <StatusBadge fallback="unknown" status={receipt?.state ?? "draft"} />
      </div>
      {models.length > 0 && (
        <div className="flex flex-wrap gap-1.5">
          {models.map((model) => (
            <AssetChip
              icon="model"
              key={model.id}
              label="Model"
              model={model.model}
              onClick={() => onSelect(model.id)}
              projectId={projectId}
              reference={nodeAsset(document, receipts, model.id)}
              value={model.title}
            />
          ))}
        </div>
      )}
      {inputs.length > 0 && (
        <div className="flex flex-wrap gap-1.5">
          {inputs.map((input) => (
            <AssetChip
              icon={
                input.output === "data" || ["train", "development", "final"].includes(input.output)
                  ? "dataset"
                  : input.output === "scores"
                    ? "eval"
                    : "file"
              }
              key={`${input.port}:${input.id}`}
              label={
                {
                  baseline: "Baseline",
                  data: block.kind === "train" ? "Training data" : "Dataset",
                  development: "Validation",
                  scores: "Candidate",
                }[input.port] ?? input.port
              }
              onClick={() => onSelect(input.id)}
              projectId={projectId}
              reference={nodeAsset(document, receipts, input.id, input.output)}
              value={input.title}
            />
          ))}
        </div>
      )}
      <FactChips facts={nodeFacts(block)} />
      {block.kind === "train" &&
        typeof output?.campaign === "string" &&
        typeof output.job === "string" && (
          <TrainingRecipe campaign={output.campaign} job={output.job} />
        )}
      <FactChips facts={results} />
      {receipt?.reused_from && (
        <Badge size="chip" title={`Recorded in run ${receipt.reused_from.run}`} variant="neutral">
          Reused result
        </Badge>
      )}
      {receipt?.current && (
        <div className="flex flex-wrap gap-1.5">
          {Object.entries(receipt.outputs)
            .filter(
              ([, value]) =>
                value.artifact ||
                value.evaluation ||
                value.deployment ||
                value.sync ||
                value.performance ||
                value.inference ||
                value.dataset
            )
            .map(([port, value]) => (
              <AssetChip
                icon={port === "scores" ? "eval" : port === "deployment" ? "server" : "file"}
                key={port}
                label="Output"
                onClick={onToggle}
                projectId={projectId}
                reference={nodeAsset(document, receipts, block.id, port)}
                value={
                  typeof value.name === "string"
                    ? value.name
                    : port === "scores"
                      ? "Evaluation results"
                      : port === "model"
                        ? "Model artifact"
                        : port === "deployment"
                          ? "Deployment"
                          : port === "traces"
                            ? "Imported traces"
                            : port === "performance"
                              ? "Serving measurements"
                              : port === "response"
                                ? "Inference response"
                                : port === "receipt"
                                  ? "Retirement receipt"
                                  : port === "report"
                                    ? "Validation report"
                                    : port === "artifact"
                                      ? "Dataset export"
                                      : port === "data"
                                        ? "Dataset"
                                        : "Predictions"
                }
              />
            ))}
        </div>
      )}
      {attempts > 1 && (
        <Badge size="chip" variant="neutral">
          {attempts} attempts
        </Badge>
      )}
    </div>
  );
}
