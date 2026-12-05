import { useQuery } from "@tanstack/react-query";

import api from "@/client";
import { MetricBars } from "@/components/evaluations/metric-bars";
import { asRunSummary } from "@/components/evaluations/run-comparison";
import { ComparisonMetricBars } from "@/components/model-workflows/comparison-metrics";
import { Button } from "@/components/ui/button";
import { LoadingState } from "@/components/ui/spinner";
import { useEvalRunGroupQuery, useEvalRunQuery } from "@/hooks/use-evaluations";
import { ApiError } from "@/lib/api-error";
import { ExecutionCard } from "./execution-card";

export function EvaluationExecution({
  id,
  projectId,
  open,
  onOpenChange,
  onInspect,
}: {
  id: string;
  projectId: string;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onInspect?: () => void;
}) {
  const native = useQuery({
    queryFn: () => api.nativeEvaluations.nativeEvaluationsRetrieve({ id }),
    queryKey: ["native-evaluation", "execution", id],
    refetchInterval: (query) =>
      query.state.data &&
      !["completed", "failed", "cancelled", "submission_unknown"].includes(query.state.data.state)
        ? 5_000
        : false,
    retry: false,
  });
  const missing = native.isError && native.error instanceof ApiError && native.error.status === 404;
  const run = useEvalRunQuery(missing ? id : undefined);
  const group = useEvalRunGroupQuery(projectId, open ? run.data?.group || undefined : undefined);
  const runs = group.data?.results.length ? group.data.results : run.data ? [run.data] : [];
  const failed = native.isError && !missing;
  return (
    <ExecutionCard
      onInspect={onInspect}
      onOpenChange={onOpenChange}
      open={open}
      status={native.data?.state ?? run.data?.status}
      summary={
        native.data ? (
          <ComparisonMetricBars
            baselineKey={native.data.config?.baseline}
            colorIndices={{}}
            comparisons={native.data.results?.comparisons ?? {}}
            names={Object.fromEntries(
              (native.data.config?.participants ?? []).map(
                (participant: { key: string; name: string }) => [participant.key, participant.name]
              )
            )}
            summaryOnly
          />
        ) : undefined
      }
      title="Evaluation run"
    >
      {native.isPending && <LoadingState label="Loading evaluation" />}
      {failed && (
        <Button onClick={() => void native.refetch()} size="xs" variant="outline">
          Retry evaluation
        </Button>
      )}
      {open && native.data && (
        <ComparisonMetricBars
          baselineKey={native.data.config?.baseline}
          colorIndices={Object.fromEntries(
            (native.data.config?.participants ?? []).map(
              (participant: { key: string }, index: number) => [participant.key, index]
            )
          )}
          comparisons={native.data.results?.comparisons ?? {}}
          names={Object.fromEntries(
            (native.data.config?.participants ?? []).map(
              (participant: { key: string; name: string }) => [participant.key, participant.name]
            )
          )}
        />
      )}
      {open && missing && run.isPending && <LoadingState label="Loading evaluation" />}
      {open && missing && run.isError && (
        <Button onClick={() => void run.refetch()} size="xs" variant="outline">
          Retry evaluation
        </Button>
      )}
      {open && missing && runs.length > 0 && (
        <MetricBars
          benchmark="All runs"
          description="Mean score by run · Higher is better."
          embedded
          emptyHint="No scored results yet."
          percentage
          rows={runs.flatMap((item, colorIndex) => {
            const value = asRunSummary(item.summary).score;
            return typeof value === "number" && Number.isFinite(value)
              ? [{ colorIndex, key: item.id, name: item.label || item.name, value }]
              : [];
          })}
          title="Aggregate score"
        />
      )}
    </ExecutionCard>
  );
}
