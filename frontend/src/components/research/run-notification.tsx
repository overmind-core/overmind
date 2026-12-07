import { useEffect } from "react";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useNavigate } from "@tanstack/react-router";

import api from "@/client";
import { NotifyWhenDone } from "@/components/ai-components/notify-when-done";
import { notify } from "@/lib/notify";
import type { ExperimentRun } from "./document";

export function RunNotification({ projectId, run }: { projectId: string; run?: ExperimentRun }) {
  const client = useQueryClient();
  const navigate = useNavigate();
  const key = ["slack-run-notification", projectId, run?.id];
  const status = useQuery({
    enabled: !!run,
    queryFn: () =>
      api.slackIntegrations.slackIntegrationsRunsRetrieve({ id: projectId, run: run!.id }),
    queryKey: key,
    refetchInterval: run?.state === "running" ? 15000 : false,
  });
  const subscription = useMutation({
    mutationFn: ({ enabled, runId }: { enabled: boolean; runId: string }) =>
      api.slackIntegrations.slackIntegrationsRunsPartialUpdate({
        id: projectId,
        patchedSlackRunNotificationRequest: { enabled },
        run: runId,
      }),
    onError: (error) => notify.error(error, "Couldn't update run notifications"),
    onSuccess: (result, { runId }) =>
      client.setQueryData(["slack-run-notification", projectId, runId], result),
  });
  useEffect(() => {
    if (status.error) notify.error(status.error, "Couldn't load run notifications");
  }, [status.error]);
  const phase = !run
    ? "idle"
    : run.state === "completed"
      ? "done"
      : run.state === "failed"
        ? "failed"
        : run.state === "blocked" ||
            run.state === "cancelled" ||
            run.state === "unmet" ||
            run.state === "exhausted"
          ? run.state
          : "running";
  return (
    <NotifyWhenDone
      available={status.data?.available ?? false}
      completedAt={run?.completed_at}
      destination={status.data?.channelName}
      enabled={status.data?.enabled ?? false}
      key={run?.id ?? "draft"}
      onChange={(enabled) => run && subscription.mutate({ enabled, runId: run.id })}
      onConnect={() => void navigate({ search: { projectId }, to: "/integrations" })}
      pending={status.isPending || status.isError || subscription.isPending}
      phase={phase}
      startedAt={run?.created_at}
    />
  );
}
