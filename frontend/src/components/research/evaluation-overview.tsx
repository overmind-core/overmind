import { AssetChip, AssetRow } from "./asset-chip";
import { nodeAsset } from "./asset-reference";
import type { ExperimentDocument, NodeReceipt } from "./document";
import { EvalSetChip } from "./eval-set-chip";
import { NativeEvaluationAssets } from "./native-evaluation-assets";
import { evaluationContext, evaluationGroups } from "./node-overview-data";
import { currentReceipt } from "./stage-graph";

export function EvaluationOverview({
  document,
  receipts,
  onSelect,
  projectId,
}: {
  document: ExperimentDocument;
  receipts: NodeReceipt[];
  onSelect: (id: string | null) => void;
  projectId: string;
}) {
  return (
    <div className="space-y-2">
      {evaluationGroups(document).flatMap((group) =>
        group.nodes.flatMap((node) => {
          const context = evaluationContext(document, node.id);
          const scores = currentReceipt(node, receipts)?.outputs.scores;
          const evaluationId = scores?.evaluation;
          const hasDevelopmentChecks = Array.isArray(scores?.checks) && scores.checks.length > 0;
          const settings = { ...node.operation?.arguments, ...node.config };
          const evalSetId = settings.evaluation_set_id ?? settings.eval_set_id;
          const generation = node.operation?.arguments.generation as { kind?: string } | undefined;
          const nativeSuite =
            node.operation?.tool === "benchmark"
              ? generation?.kind === "tool_calls"
                ? "Tool-use benchmarks"
                : generation?.kind === "rouge"
                  ? "ROUGE benchmarks"
                  : "Decision benchmarks"
              : undefined;
          const edit = () => onSelect(node.id);
          return (group.candidates.length ? group.candidates : [undefined]).map((candidate) => (
            <div className="space-y-2" key={`${node.id}:${candidate?.id ?? "unbound"}`}>
              <AssetRow label={node.title}>
                <AssetChip
                  icon="model"
                  label="Model"
                  model={candidate?.model}
                  onClick={candidate ? () => onSelect(candidate.nodeId ?? candidate.id) : edit}
                  projectId={projectId}
                  reference={
                    candidate && !candidate.nodeId
                      ? nodeAsset(document, receipts, candidate.id)
                      : undefined
                  }
                  value={candidate?.title ?? "Choose model"}
                />
                {typeof evaluationId === "string" ? (
                  <NativeEvaluationAssets id={evaluationId} projectId={projectId} />
                ) : (
                  <>
                    <AssetChip
                      icon="dataset"
                      label="Dataset"
                      onClick={context.datasets[0] ? () => onSelect(context.datasets[0].id) : edit}
                      projectId={projectId}
                      reference={
                        context.datasets[0]
                          ? nodeAsset(
                              document,
                              receipts,
                              context.datasets[0].id,
                              context.datasets[0].partition
                            )
                          : undefined
                      }
                      value={
                        context.datasets.map((data) => data.title).join(", ") || "Choose dataset"
                      }
                    />
                    {typeof evalSetId === "string" ? (
                      <EvalSetChip id={evalSetId} projectId={projectId} />
                    ) : (
                      <AssetChip
                        icon="eval"
                        label="Eval set"
                        onClick={edit}
                        projectId={projectId}
                        reference={
                          hasDevelopmentChecks
                            ? nodeAsset(document, receipts, node.id, "scores")
                            : undefined
                        }
                        value={
                          hasDevelopmentChecks
                            ? "Development checks"
                            : (context.evaluation ?? nativeSuite ?? "Not specified")
                        }
                      />
                    )}
                  </>
                )}
              </AssetRow>
            </div>
          ));
        })
      )}
    </div>
  );
}
