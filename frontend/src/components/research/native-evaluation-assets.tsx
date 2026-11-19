import { useQuery } from "@tanstack/react-query";

import api from "@/client";
import { AssetChip } from "./asset-chip";

export function NativeEvaluationAssets({ id, projectId }: { id: string; projectId: string }) {
  const query = useQuery({
    queryFn: () => api.nativeEvaluations.nativeEvaluationsRetrieve({ id }),
    queryKey: ["native-evaluation", id],
    refetchInterval: (query) =>
      query.state.data && !["completed", "failed", "cancelled"].includes(query.state.data.state)
        ? 5000
        : false,
    staleTime: 30_000,
  });
  if (!query.data)
    return (
      <>
        <AssetChip
          icon="dataset"
          label="Dataset"
          onClick={query.isError ? () => void query.refetch() : undefined}
          projectId={projectId}
          value={query.isError ? "Retry" : "Loading…"}
        />
        <AssetChip icon="eval" label="Eval set" projectId={projectId} value="—" />
      </>
    );
  const suite = query.data.finalSuite;
  const generation = query.data.config?.generation;
  const benchmarks = !generation
    ? "Decision benchmarks"
    : generation.kind === "tool_calls"
      ? "Tool-use benchmarks"
      : generation.kind === "rouge"
        ? "ROUGE benchmarks"
        : "Benchmark tests";
  return (
    <>
      <AssetChip
        icon="dataset"
        label="Dataset"
        projectId={projectId}
        reference={{ cellId: suite.id, id: suite.datasetId, kind: "dataset" }}
        value={suite.datasetName}
      />
      <AssetChip
        icon="eval"
        label="Eval set"
        projectId={projectId}
        reference={{ evaluationFormat: "decision", id: query.data.id, kind: "evalRun" }}
        value={benchmarks}
      />
    </>
  );
}
