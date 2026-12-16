import { useQuery } from "@tanstack/react-query";

import api from "@/client";
import { ActivityHistory } from "@/components/research/activity-history";
import { trainingHistory } from "@/components/research/training-history-data";
import { Alert } from "@/components/ui/alert";
import { LoadingState } from "@/components/ui/spinner";
import { errorMessage } from "@/lib/notify";
import { trainingCheckHistory } from "./training-check-history";
import { fetchTrainingMonitoring } from "./training-checks";

export function TrainingSupervision({
  jobId,
  terminal,
  objective,
}: {
  jobId: string;
  terminal: boolean;
  objective?: string;
}) {
  const history = useQuery({
    queryFn: ({ signal }) => fetchTrainingMonitoring(jobId, signal),
    queryKey: ["training-validation-loss", jobId],
    refetchInterval: terminal ? false : 5000,
  });
  const agent = useQuery({
    queryFn: ({ signal }) =>
      api.finetuningJobs.finetuningJobsTrainingAgentRetrieve({ id: jobId }, { signal }),
    queryKey: ["training-agent", jobId],
    refetchInterval: terminal ? false : 5000,
  });
  const reviews = trainingHistory(agent.data)
    .reverse()
    .map((entry) => ({
      actor: entry.author,
      at: entry.createdAt,
      details: entry.details,
      id: entry.id,
      reason: entry.reason,
      state: entry.state,
      title: entry.title,
    }));
  const entries = [...reviews, ...trainingCheckHistory(history.data?.checks ?? [], objective)].sort(
    (a, b) => new Date(b.at).getTime() - new Date(a.at).getTime()
  );
  return (
    <div aria-label="Training supervision" className="min-w-0">
      <div className="min-w-0">
        {agent.isPending && history.isPending ? (
          <LoadingState label="Loading training supervision" />
        ) : (
          <>
            {(agent.error || history.error) && (
              <Alert variant="destructive">
                {errorMessage(agent.error || history.error, "Couldn't load all training activity")}
              </Alert>
            )}
            <ActivityHistory
              animateEntries
              entries={entries}
              key={entries[0]?.id ?? "empty"}
              plainDetails
            />
          </>
        )}
      </div>
    </div>
  );
}
