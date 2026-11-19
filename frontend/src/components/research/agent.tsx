import { useRef } from "react";

import type { AppendMessage } from "@assistant-ui/react";
import { useMutation, useQueryClient } from "@tanstack/react-query";

import api from "@/client";
import { CHAT_COMPLETIONS } from "@/components/ai-components/ghost-completion";
import {
  useWorkshopRuntime,
  WorkshopConversation,
} from "@/components/datasets/workshop-conversation";
import { WorkshopQueue } from "@/components/datasets/workshop-queue";
import { WorkspaceChat, type WorkspaceChatHandle } from "@/components/datasets/workspace-chat";
import { Badge } from "@/components/ui/badge";
import { Icon, type IconName } from "@/components/ui/icons";
import type { Cell, WorkshopMessage, WorkshopMessageControlRequest } from "@/openapi";
import { activeRun, currentRun, type ExperimentRecord, runLabel } from "./document";

const referenceIcons: Record<string, { icon: IconName; color: string }> = {
  compare: { color: "text-cat-6", icon: "diff" },
  data: { color: "text-cat-2", icon: "dataset" },
  evaluate: { color: "text-cat-3", icon: "eval" },
  model: { color: "text-cat-4", icon: "models" },
  predict: { color: "text-cat-5", icon: "inference" },
  program: { color: "text-cat-1", icon: "code" },
  publish: { color: "text-cat-5", icon: "server" },
  split: { color: "text-cat-2", icon: "gitBranch" },
  train: { color: "text-cat-1", icon: "finetuning" },
  transform: { color: "text-cat-2", icon: "workshop" },
};

const emptyCells: Cell[] = [];
const noop = () => {};
const messageText = (message: AppendMessage) =>
  message.content
    .filter((part) => part.type === "text")
    .map((part) => part.text)
    .join("\n");

export function ExperimentAgent({
  record,
  fullScreen = false,
  messages,
  beforeSend,
  readOnly,
  onSelect,
  connectionError,
  runId,
}: {
  fullScreen?: boolean;
  record: ExperimentRecord;
  messages: WorkshopMessage[];
  beforeSend: () => Promise<number>;
  readOnly: boolean;
  connectionError?: unknown;
  runId?: string;
  onSelect: (id: string) => void;
}) {
  const client = useQueryClient();
  const chat = useRef<WorkspaceChatHandle>(null);
  const request = useRef({ key: "", text: "" });
  const queueRequest = useRef({ identity: "", key: "" });
  const run = runId ? record.runs.find((item) => item.id === runId) : currentRun(record);
  const active = activeRun(run);
  const stopping = run?.state === "stopping";
  const refresh = (
    saved: Awaited<ReturnType<typeof api.researchExperiments.researchExperimentsRetrieve>>
  ) => {
    client.setQueryData(["research-experiment", record.id], saved);
    void client.invalidateQueries({ queryKey: ["research-experiments"] });
  };
  const start = useMutation({
    mutationFn: async (text: string) => {
      await beforeSend();
      if (request.current.text !== text) request.current = { key: crypto.randomUUID(), text };
      return api.researchExperiments.researchExperimentsMessagesCreate({
        experimentMessageInputRequest: { requestKey: request.current.key, text },
        id: record.id,
      });
    },
    onSuccess: (saved) => {
      request.current = { key: "", text: "" };
      refresh(saved);
    },
  });
  const answerRequest = useRef({ identity: "", key: "" });
  const answer = useMutation({
    mutationFn: ({ question, text }: { question: string; text: string }) => {
      const identity = JSON.stringify({ question, text });
      if (answerRequest.current.identity !== identity)
        answerRequest.current = { identity, key: crypto.randomUUID() };
      return api.researchExperiments.researchExperimentsMessagesCreate({
        experimentMessageInputRequest: { question, requestKey: answerRequest.current.key, text },
        id: record.id,
      });
    },
    onSuccess: refresh,
  });
  const stop = useMutation({
    mutationFn: () =>
      api.researchExperiments.researchExperimentsStopCreate({
        experimentStopInputRequest: { run: run!.id },
        id: record.id,
      }),
    onSuccess: refresh,
  });
  const change = useMutation({
    mutationFn: (input: Omit<WorkshopMessageControlRequest, "requestKey">) => {
      const identity = JSON.stringify(input);
      if (identity !== queueRequest.current.identity)
        queueRequest.current = { identity, key: crypto.randomUUID() };
      return api.researchExperiments.researchExperimentsMessagesControlCreate({
        id: record.id,
        workshopMessageControlRequest: { ...input, requestKey: queueRequest.current.key },
      });
    },
    onSuccess: (saved) => {
      queueRequest.current = { identity: "", key: "" };
      refresh(saved);
    },
  });
  const queue = messages
    .filter((message) => message.id.startsWith(`${run?.id}:`) && message.status === "pending")
    .sort((a, b) => (a.queuePosition ?? 0) - (b.queuePosition ?? 0));
  const disabled = readOnly || stopping || start.isPending;
  const send = async (text: string) => {
    if (disabled) throw new Error("The experiment is not accepting messages.");
    chat.current?.open();
    await start.mutateAsync(text);
  };
  const submit = async (message: AppendMessage) => {
    const text = messageText(message).trim();
    try {
      await send(text);
    } catch {
      if (!runtime.thread.composer.getState().text) runtime.thread.composer.setText(text);
    }
  };
  const control = (
    id: string,
    command: "edit" | "move" | "remove",
    extra: { text?: string; position?: number } = {}
  ) => {
    const message = queue.find((item) => item.id === id);
    if (!message || !run || stopping || change.isPending) return;
    change.mutate({
      command,
      message: id.slice(run.id.length + 1),
      revision: message.revision ?? 0,
      ...extra,
    });
  };
  const runtime = useWorkshopRuntime(messages, {
    isRunning: active,
    isSendDisabled: disabled,
    onCancel: async () => {
      await stop.mutateAsync();
    },
    onNew: submit,
    queue: {
      edit: (id, message) => control(id, "edit", { text: messageText(message) }),
      enqueue: submit,
      items: queue.map((message) => ({
        id: message.id,
        parts: [{ text: message.text, type: "text" as const }],
        prompt: message.text,
      })),
      move: (id, placement) => {
        const remaining = queue.filter((item) => item.id !== id);
        const before = remaining.findIndex((item) => item.id === placement.insertBefore);
        const after = remaining.findIndex((item) => item.id === placement.insertAfter);
        control(id, "move", { position: before >= 0 ? before : after >= 0 ? after + 1 : 0 });
      },
      remove: (id) => control(id, "remove"),
      steer: submit,
      steerItems: [],
    },
  });
  const activity = [...messages]
    .reverse()
    .find(
      (message) =>
        message.id.startsWith(`${run?.id}:`) &&
        message.role === "activity" &&
        ["running", "preparing"].includes(message.status)
    );
  const waiting = messages.some((message) => message.status === "question_pending");
  const phase = waiting ? "Waiting for your answer" : runLabel(run);
  const status = active && activity && !waiting && !stopping ? activity.text : phase;
  return (
    <WorkspaceChat
      active={active}
      collapsedActivity={run ? status : "Ask about the experiment or describe a change…"}
      completions={[
        ...messages
          .filter((message) => message.role === "user")
          .slice(-10)
          .reverse()
          .map((message) => message.text),
        ...CHAT_COMPLETIONS,
      ]}
      controlling={stop.isPending}
      conversation={
        <WorkshopConversation
          activeTaskId={active ? run?.id : undefined}
          activity={active && !activity ? status : undefined}
          cells={emptyCells}
          messages={messages}
          nodes={record.document.nodes}
          onAnswer={async (question, text) => {
            if (readOnly) return;
            await answer.mutateAsync({ question, text });
          }}
          onCell={noop}
          onNode={onSelect}
          onSelect={noop}
          onSend={send}
          readOnly={readOnly || stopping}
        />
      }
      failure={start.error || stop.error || change.error || answer.error || connectionError}
      fullScreen={fullScreen}
      initiallyOpen={fullScreen}
      inputLabel="Research follow-up"
      label="Experiment chat"
      maxLength={8000}
      placeholder="Ask about the experiment or describe a change…"
      queue={
        run && (
          <WorkshopQueue
            change={change}
            disabled={stopping || !active}
            messages={queue}
            taskId={run.id}
          />
        )
      }
      queueing={active && !waiting}
      ref={chat}
      references={record.document.nodes.map((node) => {
        const appearance = referenceIcons[node.kind] ?? {
          color: "text-muted-foreground",
          icon: "gitBranch" as const,
        };
        const Glyph = Icon[appearance.icon];
        return {
          icon: <Glyph className={appearance.color} />,
          id: node.id,
          kind: "node",
          title: node.title,
        };
      })}
      runtime={runtime}
      selection={
        <Badge
          aria-label="Experiment phase"
          className="max-w-full truncate"
          role="status"
          variant={active ? "info" : "neutral"}
        >
          {phase}
        </Badge>
      }
      sendDisabled={disabled}
      sendHint={
        readOnly
          ? "Return to the latest revision to send a message"
          : stopping
            ? "Wait for the run to stop"
            : active
              ? "Queue a follow-up"
              : "Send message"
      }
      sending={start.isPending}
      status={status}
      stopping={stopping}
    />
  );
}
