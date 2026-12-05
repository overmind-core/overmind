import { useQuery } from "@tanstack/react-query";

import api from "@/client";
import { GeneratedRunResults } from "@/components/evaluations/generated-run-results";
import { ProbabilityEvaluationMonitor } from "@/components/evaluations/probability-evaluation-monitor";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { LoadingState } from "@/components/ui/spinner";
import { useEvalRunGroupQuery, useEvalRunQuery } from "@/hooks/use-evaluations";
import { ApiError } from "@/lib/api-error";
import { errorMessage } from "@/lib/notify";

function GeneratedResults({ id, projectId }: { id: string; projectId: string }) {
  const run = useEvalRunQuery(id);
  const group = useEvalRunGroupQuery(projectId, run.data?.group || undefined);
  if (run.error || group.error)
    return <Alert variant="destructive">{errorMessage(run.error || group.error)}</Alert>;
  if (!run.data || (run.data.group && group.isPending))
    return <LoadingState label="Loading recorded examples" />;
  return (
    <GeneratedRunResults runs={group.data?.results.length ? group.data.results : [run.data]} />
  );
}

export function EvaluationResult({ id, projectId }: { id: string; projectId: string }) {
  const query = useQuery({
    queryFn: ({ signal }) => api.nativeEvaluations.nativeEvaluationsRetrieve({ id }, { signal }),
    queryKey: ["native-evaluation", id],
    refetchInterval: (query) =>
      query.state.data &&
      !["completed", "failed", "cancelled", "submission_unknown"].includes(query.state.data.state)
        ? 5000
        : false,
    retry: false,
  });
  if (query.error instanceof ApiError && query.error.status === 404)
    return <GeneratedResults id={id} projectId={projectId} />;
  if (query.isError)
    return (
      <Alert variant="destructive">
        {errorMessage(query.error)}
        <Button onClick={() => void query.refetch()} size="xs" variant="outline">
          Retry
        </Button>
      </Alert>
    );
  if (!query.data) return <LoadingState label="Loading recorded results" />;
  return <ProbabilityEvaluationMonitor key={id} plan={query.data} />;
}
