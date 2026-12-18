import { useCallback } from "react";

import { useQuery, useQueryClient } from "@tanstack/react-query";

import api from "@/client";
import {
  type AgentAction,
  type AgentTaskDetail,
  AgentTaskDetailFromJSON,
  ChatFromJSON,
  EvalRunDetailFromJSON,
  FinetuningJobFromJSON,
  NativeEvaluationFromJSON,
  WorkshopTaskFromJSON,
} from "@/openapi";
import { useEventStream } from "./use-event-stream";

const channels = {
  "agent-chat": {
    open: (id: string, signal: AbortSignal) =>
      api.agentChats.agentChatsLiveRetrieveRaw({ id }, { signal }),
    parse: ChatFromJSON,
  },
  "agent-execution": {
    open: (id: string, signal: AbortSignal) =>
      api.agentTasks.agentTasksLiveRetrieveRaw({ id }, { signal }),
    parse: AgentTaskDetailFromJSON,
  },
  "eval-run": {
    open: (id: string, signal: AbortSignal) =>
      api.evalRuns.evalRunsLiveRetrieveRaw({ id }, { signal }),
    parse: EvalRunDetailFromJSON,
  },
  "finetuning-job": {
    open: (id: string, signal: AbortSignal) =>
      api.finetuningJobs.finetuningJobsLiveRetrieveRaw({ id }, { signal }),
    parse: FinetuningJobFromJSON,
  },
  "native-evaluation": {
    open: (id: string, signal: AbortSignal) =>
      api.nativeEvaluations.nativeEvaluationsLiveRetrieveRaw({ id }, { signal }),
    parse: NativeEvaluationFromJSON,
  },
  "workshop-task": {
    open: (id: string, signal: AbortSignal) =>
      api.workshopTasks.workshopTasksLiveRetrieveRaw({ id }, { signal }),
    parse: WorkshopTaskFromJSON,
  },
};

export function useLiveDetail(
  kind: keyof typeof channels,
  id: string | undefined,
  enabled: boolean,
  project?: string
) {
  const client = useQueryClient();
  const connect = useCallback(
    async (signal: AbortSignal) => {
      const response = await channels[kind].open(id!, signal);
      return response.raw;
    },
    [kind, id]
  );
  useEventStream<{ type: string; record?: { id: string } }>(!!id && enabled && connect, (event) => {
    const queryKey = project ? [kind, project, id] : [kind, id];
    if (event.type === "unavailable") {
      void client.resetQueries({ exact: true, queryKey });
    } else if (event.type === "detail" && event.record?.id === id) {
      client.setQueryData(queryKey, channels[kind].parse(event.record));
    }
  });
}

export function nativeActionActive(action: AgentAction) {
  return ["running", "prepared", "submission_unknown", "cancel_requested"].includes(
    action.result?.native_execution?.state
  );
}

// Native actions can outlive the decision episode that started them.
export function hasLiveWork(task: AgentTaskDetail) {
  const participants = task.result?.participants;
  return (
    !["failed", "cancelled", "succeeded"].includes(task.state) ||
    task.actions.some(nativeActionActive) ||
    (Array.isArray(participants) &&
      participants.some((participant) => participant.actions?.some(nativeActionActive)))
  );
}

export function useAgentExecution(project: string, id?: string) {
  const query = useQuery({
    enabled: !!id,
    queryFn: ({ signal }) => api.agentTasks.agentTasksRetrieve({ id: id! }, { signal }),
    queryKey: ["agent-execution", project, id],
  });
  useLiveDetail("agent-execution", id, !!query.data && hasLiveWork(query.data), project);
  return query;
}
