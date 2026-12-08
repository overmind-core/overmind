import { useCallback, useState } from "react";

import apiClient from "@/client";
import { useEventStream } from "@/hooks/use-event-stream";

export function useTrainingSteps(jobId: string, enabled: boolean) {
  const [latest, setLatest] = useState<{
    jobId: string;
    attempt: string;
    step: number;
    total: number;
  }>();
  const connect = useCallback(
    async (signal: AbortSignal) => {
      const response = await apiClient.finetuningJobs.finetuningJobsLiveProgressRetrieveRaw(
        { id: jobId },
        { signal }
      );
      return response.raw;
    },
    [jobId]
  );
  useEventStream<{ type: string; attempt: string; step: number; total_steps: number }>(
    enabled && connect,
    (event) => {
      if (
        event.type !== "step" ||
        typeof event.attempt !== "string" ||
        !Number.isInteger(event.step) ||
        !Number.isInteger(event.total_steps) ||
        event.step < 0 ||
        event.step > event.total_steps ||
        event.total_steps <= 0
      )
        return;
      setLatest((previous) =>
        previous?.jobId === jobId &&
        previous.attempt === event.attempt &&
        previous.step >= event.step
          ? previous
          : { attempt: event.attempt, jobId, step: event.step, total: event.total_steps }
      );
    }
  );
  return enabled && latest?.jobId === jobId ? latest : undefined;
}
