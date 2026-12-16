import { useEffect, useRef, useState } from "react";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useNavigate } from "@tanstack/react-router";
import { toast } from "sonner";

import api from "@/client";
import { ChatThread, ChatThreadUserMessage } from "@/components/ai-components/chat-thread";
import { Markdown } from "@/components/ai-components/markdown";
import { MessageActions } from "@/components/ai-components/message-actions";
import { RunStatus } from "@/components/ai-components/run-status";
import { AssistantComposer, type ComposerHandle } from "@/components/assistant/assistant-composer";
import { ConnectionBackground } from "@/components/connection-scene";
import { CreateProjectDialog } from "@/components/create-project";
import { ProjectRequiredEmptyState } from "@/components/project-required-empty-state";
import { HomeQuickstart } from "@/components/quickstart/home-quickstart";
import { AgentIdentityIcon } from "@/components/research/agent-icon";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import { PageHeader } from "@/components/ui/page-header";
import { PageShell } from "@/components/ui/page-shell";
import { LoadingState, Spinner } from "@/components/ui/spinner";
import { AgentTaskActivity } from "@/components/workspace/agent-task-activity";
import { WhatsNewDialog } from "@/components/workspace/whats-new-dialog";
import { useProjectDatasetsQuery } from "@/hooks/use-datasets";
import { datasetWorkspaces } from "@/lib/dataset-workspaces";
import type { MentionEntity } from "@/lib/entity-mentions";
import { errorMessage } from "@/lib/notify";
import { localStore } from "@/lib/storage";
import { cn } from "@/lib/utils";
import type { Chat } from "@/openapi";

interface HomeSearch {
  chat?: string;
  projectId?: string;
  workspace?: string;
  experiment?: string;
  createProject?: "new";
}

function OvermindChat({
  projectId,
  initialChat,
  workspace,
  active,
}: {
  projectId: string;
  initialChat?: string;
  workspace?: string;
  active: boolean;
}) {
  const navigate = useNavigate();
  const client = useQueryClient();
  const storageKey = `overmind-chat:${projectId}:${workspace ?? "home"}`;
  const [chatId, setChatId] = useState<string | undefined>(
    () => initialChat ?? localStore.get(storageKey) ?? undefined
  );
  const composerRef = useRef<ComposerHandle>(null);
  const [selected, setSelected] = useState<string[]>([]);
  const [targetAgent, setTargetAgent] = useState<MentionEntity | null>(null);
  const [routeDirectly, setRouteDirectly] = useState(true);
  const [composerKey, setComposerKey] = useState(0);
  const datasetsQuery = useProjectDatasetsQuery(projectId, active);
  const datasets = datasetWorkspaces(datasetsQuery.data ?? []);

  const agentsQuery = useQuery({
    enabled: active,
    queryFn: () => api.managedAgents.managedAgentsCardsList({ page: 1, project: projectId }),
    queryKey: ["agent-cards-home", projectId],
    refetchInterval: 5000,
  });

  const agentCards = agentsQuery.data?.results ?? [];
  const liveTarget = targetAgent
    ? agentCards.find((agent) => agent.id === targetAgent.id)
    : undefined;

  useEffect(() => {
    if (initialChat) localStore.set(storageKey, initialChat);
  }, [initialChat, storageKey]);
  const pendingKey = `${storageKey}:${chatId ?? "new"}:pending`;
  const retry = useRef<{ text: string; key: string; chatKey: string } | undefined>(undefined);
  useEffect(() => {
    try {
      retry.current = JSON.parse(localStore.get(pendingKey) ?? "null") ?? undefined;
    } catch {
      localStore.remove(pendingKey);
    }
    if (retry.current) composerRef.current?.compose({ prompt: retry.current.text });
  }, [pendingKey]);
  const queryKey = ["agent-chat", projectId, chatId];
  const chat = useQuery({
    enabled: !!chatId && active,
    queryFn: () => api.agentChats.agentChatsRetrieve({ id: chatId! }),
    queryKey,
    refetchInterval: (q) =>
      q.state.data?.tasks.some((task) => ["queued", "running", "waiting"].includes(task.state))
        ? 1500
        : false,
  });
  const messages = chat.data?.messages ?? [];
  const tasks = chat.data?.tasks ?? [];
  const activeTask = tasks.find((task) => ["queued", "running", "waiting"].includes(task.state));
  const update = (value: Chat) => client.setQueryData(["agent-chat", projectId, value.id], value);

  const stopChat = useMutation({
    mutationFn: (taskId: string) =>
      api.agentChats.agentChatsCancelCreate({
        chatCancelRequest: { task: taskId },
        id: chatId!,
      }),
    onSuccess: (value) => {
      update(value);
      void client.invalidateQueries({ queryKey: ["agent-executions", projectId] });
    },
  });

  const send = useMutation({
    mutationFn: async (text: string) => {
      const draft = text.trim();
      if (targetAgent && routeDirectly) {
        const created = await api.managedAgents.managedAgentsTasksCreate({
          agentTaskInputRequest: { requestKey: crypto.randomUUID(), text: draft },
          id: targetAgent.id,
        });
        return { kind: "agent" as const, task: created };
      }
      if (!retry.current || retry.current.text !== draft)
        retry.current = { chatKey: crypto.randomUUID(), key: crypto.randomUUID(), text: draft };
      const request = retry.current;
      localStore.set(pendingKey, JSON.stringify(request));
      let id = chatId;
      if (!id) {
        const created = await api.agentChats.agentChatsCreate({
          chatCreateRequest: { project: projectId, requestKey: request.chatKey },
        });
        id = created.id;
        update(created);
      }
      const result = await api.agentChats.agentChatsMessagesCreate({
        chatMessageInputRequest: {
          requestKey: request.key,
          text: request.text,
        },
        id,
      });
      return { chat: result, kind: "chat" as const };
    },
    onSuccess: (outcome) => {
      if (outcome.kind === "agent") {
        const agentName = targetAgent?.label ?? outcome.task.name;
        const agentId = targetAgent?.id;
        void client.invalidateQueries({ queryKey: ["agent-executions", projectId] });
        void client.invalidateQueries({ queryKey: ["agent-cards", projectId] });
        toast.success(`Dispatched to ${agentName}`, {
          action: {
            label: "Open run",
            onClick: () =>
              void navigate({
                search: { bot: agentId, projectId, run: outcome.task.id },
                to: "/bots",
              }),
          },
        });
        setTargetAgent(null);
        setSelected([]);
        setComposerKey((key) => key + 1);
        return;
      }
      const value = outcome.chat;
      update(value);
      void client.invalidateQueries({ queryKey: ["agent-chats", projectId] });
      localStore.set(storageKey, value.id);
      setChatId(value.id);
      if (initialChat !== value.id)
        void navigate({ replace: true, search: { chat: value.id, projectId, workspace }, to: "/" });
      setTargetAgent(null);
      setSelected([]);
      setComposerKey((key) => key + 1);
      retry.current = undefined;
      localStore.remove(pendingKey);
    },
  });

  const fresh = () => {
    if (initialChat) void navigate({ search: { projectId, workspace }, to: "/" });
    localStore.remove(storageKey);
    localStore.remove(pendingKey);
    setChatId(undefined);
    setSelected([]);
    setTargetAgent(null);
    setComposerKey((key) => key + 1);
    retry.current = undefined;
    send.reset();
  };

  const targetState = liveTarget?.activityState ?? targetAgent?.status ?? "ready";
  const targetBusy = targetState === "running" || targetState === "queued";
  const targetPaused = liveTarget ? !liveTarget.enabled : targetState === "paused";

  const routingBanner =
    targetAgent || activeTask ? (
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border/60 bg-wash-subtle px-3 py-1.5 text-xs">
        {targetAgent ? (
          <>
            <div className="flex min-w-0 items-center gap-2">
              {targetAgent.icon ? (
                <AgentIdentityIcon
                  className="size-3.5 shrink-0 text-foreground"
                  name={targetAgent.icon}
                />
              ) : (
                <Icon.agent aria-hidden className="size-3.5 shrink-0 text-foreground" />
              )}
              <span className="truncate text-foreground">
                {routeDirectly
                  ? `Direct run with @${targetAgent.label}`
                  : `Mentioning @${targetAgent.label} in chat`}
              </span>
              {targetBusy ? (
                <span className="inline-flex shrink-0 items-center gap-1 text-info">
                  <Spinner size="sm" />
                  Busy · will queue
                </span>
              ) : targetPaused ? (
                <span className="shrink-0 text-warning">Agent paused</span>
              ) : null}
            </div>
            <div className="flex shrink-0 items-center gap-1.5">
              <Button
                onClick={() => setRouteDirectly((current) => !current)}
                size="xs"
                type="button"
                variant="secondary"
              >
                {routeDirectly ? "Let Overmind lead" : `Route to ${targetAgent.label}`}
              </Button>
              <Button
                aria-label="Clear agent route"
                onClick={() => setTargetAgent(null)}
                size="icon-xs"
                type="button"
                variant="ghost"
              >
                <Icon.close />
              </Button>
            </div>
          </>
        ) : activeTask ? (
          <>
            <div className="flex min-w-0 items-center gap-2">
              <span className="truncate text-foreground">{activeTask.name}</span>
              <RunStatus phase="running" startedAt={activeTask.createdAt.toISOString()} />
            </div>
            <Button
              disabled={stopChat.isPending}
              onClick={() => stopChat.mutate(activeTask.id)}
              size="xs"
              type="button"
              variant="secondary"
            >
              {stopChat.isPending ? <Spinner size="sm" /> : <Icon.stop aria-hidden />}
              Stop
            </Button>
          </>
        ) : null}
      </div>
    ) : null;

  const composer = (
    <AssistantComposer
      banner={routingBanner}
      datasets={datasets.filter((dataset) => selected.includes(dataset.id))}
      key={composerKey}
      onAddDataset={(dataset) =>
        setSelected((current) =>
          current.includes(dataset.id) ? current : [...current, dataset.id]
        )
      }
      onMentionAgent={(entity) => {
        setTargetAgent(entity);
        setRouteDirectly(true);
      }}
      onRemoveDataset={(id) => setSelected((current) => current.filter((value) => value !== id))}
      onStarted={() => undefined}
      placeholder={
        targetAgent && routeDirectly
          ? `Ask @${targetAgent.label} to run a task…`
          : activeTask
            ? "Send a follow-up…"
            : "Ask anything or type @ to mention an agent…"
      }
      projectId={projectId}
      ref={composerRef}
      sendMessage={async (message, sources) => {
        const text = sources.length
          ? `${message}\n\nAttached dataset versions:\n${sources.join("\n")}`
          : message;
        const outcome = await send.mutateAsync(text);
        return outcome.kind === "agent" ? outcome.task.id : outcome.chat.id;
      }}
    />
  );

  const byParent = new Map<string, typeof tasks>();
  for (const task of tasks) {
    if (task.parent) byParent.set(task.parent, [...(byParent.get(task.parent) ?? []), task]);
  }
  const family = (task: (typeof tasks)[number]): typeof tasks => [
    task,
    ...(byParent.get(task.id) ?? []).flatMap(family),
  ];
  const lastRequest = new Map(
    messages
      .filter((message) => message.role === "user")
      .map((message) => [message.task, message.id])
  );
  const roots = new Map(tasks.filter((task) => !task.parent).map((task) => [task.id, task]));

  return (
    <PageShell
      className="workshop-stage relative isolate gap-0 overflow-hidden"
      header={null}
      variant="full"
    >
      {!chatId && <ConnectionBackground />}
      <header className="relative z-10 flex min-h-12 shrink-0 items-center justify-between gap-3 border-b border-border/70 bg-background/80 px-4">
        <div className="flex min-w-0 items-center gap-2">
          <img alt="" className="size-5" src="/favicon.png" />
          <h1 className="truncate text-sm">{chat.data?.title ?? "Overmind"}</h1>
          {activeTask && (
            <span
              className={cn(
                "hidden items-center gap-1.5 rounded-sm border border-info/40 bg-info/10 px-2 py-0.5 text-xs text-info sm:inline-flex"
              )}
            >
              <Spinner size="sm" />
              Running
            </span>
          )}
        </div>
        <Button
          aria-label="New chat"
          disabled={send.isPending}
          onClick={fresh}
          size="sm"
          variant="secondary"
        >
          <Icon.add />
          New chat
        </Button>
      </header>
      {!chatId ? (
        <section
          aria-label="Chat with Overmind"
          className="relative flex min-h-0 flex-1 flex-col overflow-auto"
        >
          <div className="m-auto flex w-full max-w-3xl flex-col gap-5 px-5 py-8">
            <PageHeader className="justify-center" title="Ask Overmind" />
            {composer}
            {active && (
              <HomeQuickstart
                onPrompt={(draft) => {
                  if (draft.datasetId) setSelected([draft.datasetId]);
                  composerRef.current?.compose(draft);
                }}
                projectId={projectId}
              />
            )}
          </div>
        </section>
      ) : (
        <div className="relative flex min-h-0 flex-1 flex-col">
          {chat.isPending && <LoadingState label="Loading conversation" />}
          <ChatThread
            className="min-h-0 flex-1"
            id={chatId}
            label="Overmind conversation"
            messages={messages}
            renderMessage={(message) => {
              const root = roots.get(message.task);
              if (message.role === "user")
                return (
                  <div className="space-y-4">
                    <ChatThreadUserMessage text={message.text} />
                    {root && lastRequest.get(message.task) === message.id && (
                      <AgentTaskActivity
                        onUpdate={() => chat.refetch()}
                        showResult={false}
                        tasks={family(root)}
                      />
                    )}
                  </div>
                );
              return (
                <div className="space-y-2">
                  <div className="flex items-center gap-2 text-xs text-muted-foreground">
                    <img alt="" className="size-4" src="/favicon.png" />
                    {tasks.find((t) => t.id === message.task)?.name ?? "Overmind"}
                  </div>
                  <Markdown text={message.text} />
                  <MessageActions text={message.text} />
                </div>
              );
            }}
            status={send.isPending ? "submitted" : "ready"}
          />
          <div className="mx-auto w-full max-w-3xl px-4 pb-4 pt-2">{composer}</div>
        </div>
      )}
      {chat.error && (
        <Alert className="relative mx-5 mb-4" variant="destructive">
          {errorMessage(chat.error)}
        </Alert>
      )}
    </PageShell>
  );
}

export function HomeWorkspace({ search, active }: { search: HomeSearch; active: boolean }) {
  const navigate = useNavigate();
  const [whatsNewOpen, setWhatsNewOpen] = useState(true);
  return (
    <div className="workspace-home relative isolate flex min-h-0 flex-1 flex-col overflow-hidden p-4 md:p-6">
      {search.projectId && (
        <WhatsNewDialog
          onOpenChange={setWhatsNewOpen}
          open={active && whatsNewOpen && search.createProject !== "new"}
          projectId={search.projectId}
        />
      )}
      <CreateProjectDialog
        onOpenChange={(open) => {
          if (!open) void navigate({ search: { ...search, createProject: undefined }, to: "/" });
        }}
        open={search.createProject === "new"}
      />
      {search.projectId ? (
        <OvermindChat
          active={active}
          initialChat={search.chat}
          key={`${search.projectId}:${search.workspace ?? "home"}:${search.chat ?? ""}`}
          projectId={search.projectId}
          workspace={search.workspace}
        />
      ) : (
        <ProjectRequiredEmptyState />
      )}
    </div>
  );
}
