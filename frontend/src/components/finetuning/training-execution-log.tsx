import { useCallback, useState } from "react";

import apiClient from "@/client";
import {
  TerminalOutput,
  type TerminalResultStatus,
} from "@/components/ai-components/terminal-result";
import type { ExperimentSnapshot } from "@/components/finetuning/job-snapshot";
import { useEventStream } from "@/hooks/use-event-stream";
import type { TrainingExecutionLog } from "@/openapi";

export function TrainingExecutionLogView({
  snapshot,
  replaying,
  output,
  open,
}: {
  snapshot: ExperimentSnapshot;
  replaying: boolean;
  output: string;
  open: boolean;
}) {
  const [log, setLog] = useState<TrainingExecutionLog>();
  const [finished, setFinished] = useState<string>();
  const state = snapshot.job.status as string;
  const status: TerminalResultStatus =
    state === "succeeded"
      ? "success"
      : state === "failed"
        ? "failed"
        : state === "cancelled"
          ? "stopped"
          : state === "queued" || state === "awaiting_launch"
            ? "pending"
            : "running";
  const connect = useCallback(
    async (signal: AbortSignal) => {
      const response = await apiClient.finetuningJobs.finetuningJobsExecutionLogRetrieveRaw(
        { id: snapshot.job.id, stream: true },
        { signal }
      );
      return response.raw;
    },
    [snapshot.job.id]
  );
  useEventStream<TrainingExecutionLog & { type: string }>(
    !replaying && open && finished !== state && connect,
    (event) => {
      if (event.type !== "log") return;
      setLog((previous) =>
        event.unavailable && previous?.output
          ? { ...event, output: previous.output, truncated: previous.truncated }
          : event
      );
      if (["succeeded", "failed", "cancelled"].includes(event.status) && !event.unavailable) {
        setFinished(event.status);
      }
    }
  );
  if (!open) return null;
  return (
    <div className="w-full min-w-0">
      <TerminalOutput output={log?.output || output} status={status} truncated={log?.truncated} />
      {log?.unavailable && (
        <p className="mt-1 text-xs text-muted-foreground" role="status">
          Live output unavailable. Reconnecting…
        </p>
      )}
    </div>
  );
}
