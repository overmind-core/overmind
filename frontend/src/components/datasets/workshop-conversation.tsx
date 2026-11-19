import { createContext, lazy, Suspense, useContext, useMemo, useState } from "react";

import {
  type ExternalStoreAdapter,
  type ThreadMessageLike,
  useExternalStoreRuntime,
} from "@assistant-ui/react";
import type { UIMessage } from "ai";
import { Streamdown } from "streamdown";

import { ChatThread, ChatThreadUserMessage } from "@/components/ai-components/chat-thread";
import { CursorQuestionsPanel } from "@/components/ai-components/cursor-questions-panel";
import { InterruptedReply } from "@/components/ai-components/interrupted-reply";
import { MessageActions } from "@/components/ai-components/message-actions";
import { quoteReply, SelectionActions } from "@/components/ai-components/selection-actions";
import { type ToolCall, ToolCallGroup } from "@/components/ai-components/tool-call-card";
import { ScriptCode } from "@/components/datasets/notebook/script-code";
import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import { workshopCode } from "@/lib/code-highlighting";
import { PROSE } from "@/lib/typography";
import type { Cell, WorkshopCellReference, WorkshopInteraction, WorkshopMessage } from "@/openapi";
import { ActivityLines, activityIcon } from "./chat-activity";
import { useWorkspaceChatDraft } from "./workspace-chat-draft";

const WorkshopPresentationView = lazy(() => import("./workshop-presentation"));
type ConversationMessage = WorkshopMessage & {
  steps?: WorkshopMessage[];
  entries?: WorkshopMessage[];
};
const activityLabels: Record<string, string> = {
  completed: "Done",
  failed: "Failed",
  interrupted: "Interrupted",
  preparing: "Preparing",
  running: "Running",
};
const References = createContext<{
  cells: Cell[];
  onSelect: (id: string) => void;
  nodes?: { id: string; title: string }[];
  onNode?: (id: string) => void;
}>({ cells: [], onSelect: () => {} });

function MessageText({ text, streaming = false }: { text: string; streaming?: boolean }) {
  const { cells, nodes, onSelect, onNode } = useContext(References);
  return (
    <Streamdown
      className={`${PROSE} workshop-message-text text-xs leading-relaxed`}
      components={{
        a: ({ href, children }) => {
          const node = href?.startsWith("#node=") ? href.slice(6) : null;
          const cell = href?.startsWith("#cell=") ? href.slice(6) : null;
          if (node || cell) {
            const exists = node
              ? nodes?.some((item) => item.id === node)
              : cells.some((item) => item.id === cell);
            return exists ? (
              <Button
                className="inline-flex max-w-full align-baseline"
                onClick={() => (node ? onNode?.(node) : onSelect(cell!))}
                size="xs"
                variant="secondary"
              >
                <Icon.gitBranch className="size-3 text-cat-3" />
                {children}
              </Button>
            ) : (
              <span>{children}</span>
            );
          }
          return (
            <a
              className="text-primary underline-offset-4 hover:underline"
              href={href && /^(https?:|#|\/)/.test(href) ? href : undefined}
              rel="noopener noreferrer"
              target="_blank"
            >
              {children}
            </a>
          );
        },
        img: ({ alt }) => <span>{alt}</span>,
        strong: ({ children }) => <strong>{children}</strong>,
      }}
      controls={false}
      isAnimating={streaming}
      lineNumbers={false}
      plugins={{ code: workshopCode }}
    >
      {text.replace(/\]\(cell:([a-zA-Z0-9-]+)\)/g, "](#cell=$1)")}
    </Streamdown>
  );
}

function ActivityGroup({ steps, active }: { steps: WorkshopMessage[]; active: boolean }) {
  const [open, setOpen] = useState<boolean | undefined>();
  const calls: ToolCall[] = steps.map((step) => {
    const python = step.tool === "python" || step.tool === "execute_python";
    const Glyph = Icon[step.tool === "present" ? "chart" : activityIcon(step.tool)];
    const status =
      step.status === "failed"
        ? "error"
        : step.status === "preparing"
          ? "streaming"
          : step.status === "running"
            ? "running"
            : ["cancelled", "interrupted"].includes(step.status)
              ? "denied"
              : "done";
    return {
      detail:
        step.code?.trim() || step.error?.trim() ? (
          <div className="min-w-0 space-y-2">
            {step.code?.trim() && (
              <ScriptCode
                kind={python ? "python" : step.tool === "sql" ? "sql" : "shell"}
                source={step.code}
              />
            )}
            {step.error && <p className="text-xs text-error">{step.error}</p>}
          </div>
        ) : undefined,
      errorText: step.error || undefined,
      icon: <Glyph className="size-4 shrink-0 text-muted-foreground" />,
      id: step.id,
      name: step.tool || "action",
      status,
      title: step.text,
    };
  });
  return (
    <div className="space-y-2">
      <ActivityLines messages={steps} />
      <ToolCallGroup
        calls={calls}
        onOpenChange={setOpen}
        open={
          open ??
          (calls.some((call) => ["streaming", "running"].includes(call.status)) ||
            (active && calls.at(-1)?.status === "error"))
        }
        summary=""
      />
    </div>
  );
}

function convertMessage(message: ConversationMessage): ThreadMessageLike {
  return {
    content: (message.entries ?? [message]).map((entry) => {
      if (entry.role === "activity")
        return {
          args: {},
          argsText: entry.code || "",
          toolCallId: entry.id,
          toolName: entry.tool || "action",
          type: "tool-call" as const,
          ...(entry.status === "running" || entry.status === "preparing"
            ? {}
            : {
                isError: entry.status === "failed",
                result: entry.error || activityLabels[entry.status] || entry.status,
              }),
        };
      if (entry.presentation)
        return { data: entry, name: "workshop-result", type: "data" as const };
      return { text: entry.text, type: "text" as const };
    }),
    id: message.id,
    metadata: { custom: { workshop: message } },
    role: message.role === "user" ? "user" : "assistant",
    ...(message.role === "user"
      ? {}
      : {
          status:
            message.status === "streaming" ||
            message.status === "running" ||
            message.status === "preparing" ||
            message.steps?.some((step) => step.status === "running" || step.status === "preparing")
              ? { type: "running" as const }
              : { reason: "stop" as const, type: "complete" as const },
        }),
  };
}

export function useWorkshopRuntime(
  messages: WorkshopMessage[],
  adapter: Omit<ExternalStoreAdapter<ConversationMessage>, "messages" | "convertMessage">
) {
  const grouped = useMemo(() => groupMessages(messages), [messages]);
  return useExternalStoreRuntime({ ...adapter, convertMessage, messages: grouped });
}

export function groupMessages(messages: WorkshopMessage[]): ConversationMessage[] {
  const result: ConversationMessage[] = [];
  for (const message of messages) {
    if (
      !(message.text || message.cells?.length || message.presentation) ||
      ["pending", "delivering", "removed"].includes(message.status)
    )
      continue;
    const previous = result.at(-1);
    if (
      !message.questions &&
      !previous?.questions &&
      message.role !== "user" &&
      previous?.role !== "user" &&
      previous?.entries &&
      previous.id.split(":")[0] === message.id.split(":")[0]
    ) {
      previous.entries!.push(message);
      if (message.role === "activity") previous.steps!.push(message);
      previous.status = message.status;
      previous.cells = [
        ...new Map(
          [...(previous.cells ?? []), ...(message.cells ?? [])].map((cell) => [cell.id, cell])
        ).values(),
      ];
    } else {
      result.push({
        ...message,
        entries: [message],
        steps: message.role === "activity" ? [message] : [],
      });
    }
  }
  return result;
}

export function WorkshopConversation({
  activity,
  activeTaskId,
  messages,
  cells,
  onSelect,
  onSend,
  onCell,
  nodes,
  onNode,
  onAnswer,
  readOnly = false,
}: {
  onAnswer?: (question: string, text: string) => Promise<void>;
  readOnly?: boolean;
  nodes?: { id: string; title: string }[];
  onNode?: (id: string) => void;
  activity?: string;
  activeTaskId?: string;
  messages: WorkshopMessage[];
  cells: Cell[];
  onSelect: (id: string) => void;
  onSend: (text: string, interaction?: WorkshopInteraction) => Promise<void>;
  onCell: (cell: WorkshopCellReference) => void;
}) {
  const draft = useWorkspaceChatDraft();
  const grouped = useMemo(() => groupMessages(messages), [messages]);
  const thread: UIMessage[] = grouped.map((message) => ({
    id: message.id,
    parts: [{ text: message.text || "Activity", type: "text" }],
    role: message.role === "user" ? "user" : "assistant",
  }));
  if (activity)
    thread.push({
      id: `${activeTaskId}:progress`,
      parts: [{ text: activity, type: "text" }],
      role: "assistant",
    });
  return (
    <References.Provider value={{ cells, nodes, onNode, onSelect }}>
      <div className="workshop-history relative flex min-h-0 flex-1 flex-col">
        <SelectionActions
          actions={[
            { id: "quote", label: "Quote" },
            {
              id: "explain",
              label: "Explain",
              prompt: "Explain this finding and the evidence behind it.",
            },
          ]}
          className="flex min-h-0 flex-1 flex-col"
          disabled={!draft}
          onAction={({ message }) => draft?.(message)}
          onAsk={({ message }) => draft?.(message)}
        >
          <ChatThread
            classNames={{ content: "gap-8 px-3 pt-4 pb-10", turn: "gap-4" }}
            empty={
              <p className="text-xs text-muted-foreground">
                Conversation history will appear here.
              </p>
            }
            id={messages[0]?.id.split(":")[0]}
            jumpLabel="Scroll to latest message"
            label="Conversation"
            messages={thread}
            renderMessage={(value) => {
              const message = grouped.find((item) => item.id === value.id);
              if (!message) return <ActivityLines label={activity} messages={messages} />;
              if (message.questions && message.question)
                return (
                  <CursorQuestionsPanel
                    disabled={readOnly || !onAnswer}
                    key={message.id}
                    onSubmit={(text) =>
                      onAnswer ? onAnswer(message.question!, text) : Promise.reject()
                    }
                    questions={message.questions}
                    state={
                      message.status === "question_pending"
                        ? "pending"
                        : message.status === "question_answered"
                          ? "answered"
                          : "cancelled"
                    }
                  />
                );
              const user = message.role === "user";
              const chunks: WorkshopMessage[][] = [];
              for (const entry of message.entries ?? [message]) {
                const previous = chunks.at(-1);
                if (entry.role === "activity" && previous?.[0].role === "activity")
                  previous.push(entry);
                else chunks.push([entry]);
              }
              return (
                <article
                  aria-label={user ? "Your message" : "Overmind response"}
                  className="min-w-0"
                  data-role={message.role}
                >
                  {user ? (
                    <ChatThreadUserMessage message={value} />
                  ) : (
                    <div className="flex min-w-0 flex-col gap-3" data-slot="chat-thread-assistant">
                      {chunks.map((entries) =>
                        entries[0].role === "activity" ? (
                          <ActivityGroup
                            active={
                              !!activeTaskId &&
                              message.id === grouped.at(-1)?.id &&
                              entries === chunks.at(-1)
                            }
                            key={entries[0].id}
                            steps={entries}
                          />
                        ) : (
                          entries.map((entry) =>
                            entry.presentation ? (
                              <Suspense
                                fallback={
                                  <p className="text-xs text-muted-foreground">Loading result…</p>
                                }
                                key={entry.id}
                              >
                                <WorkshopPresentationView
                                  message={entry}
                                  messages={messages}
                                  onCell={onCell}
                                  onSend={onSend}
                                />
                              </Suspense>
                            ) : (
                              <MessageText
                                key={entry.id}
                                streaming={entry.status === "streaming"}
                                text={entry.text}
                              />
                            )
                          )
                        )
                      )}
                    </div>
                  )}
                  {!message.presentation && !!message.cells?.length && (
                    <div className={`mt-2 flex flex-wrap gap-1 ${user ? "justify-end" : ""}`}>
                      {message.cells.map((reference) => (
                        <Button
                          aria-label={`Show ${reference.name || "dataset"} cell`}
                          className="max-w-full"
                          disabled={!cells.some((cell) => cell.id === reference.id)}
                          key={reference.id}
                          onClick={() => onSelect(reference.id)}
                          size="xs"
                          variant="secondary"
                        >
                          <Icon.dataset className="text-cat-2" />
                          <span className="truncate">{reference.name || "Dataset cell"}</span>
                        </Button>
                      ))}
                    </div>
                  )}
                  {!user &&
                    message.entries?.some((entry) => entry.role === "assistant" && entry.text) && (
                      <div className="mt-2 text-muted-foreground">
                        <MessageActions
                          onQuote={
                            draft
                              ? () =>
                                  draft(
                                    quoteReply(
                                      message
                                        .entries!.filter((entry) => entry.role === "assistant")
                                        .map((entry) => entry.text)
                                        .join("\n\n")
                                    )
                                  )
                              : undefined
                          }
                          text={message.entries
                            .filter((entry) => entry.role === "assistant")
                            .map((entry) => entry.text)
                            .join("\n\n")}
                        />
                      </div>
                    )}
                  {user && message.status === "cancelled" && (
                    <p className="mt-1 text-right text-xs text-muted-foreground">
                      Not delivered · task cancelled
                    </p>
                  )}
                  {!user && ["interrupted", "cancelled"].includes(message.status) && (
                    <InterruptedReply
                      className="mt-2"
                      continueLabel="Draft follow-up"
                      onContinue={
                        !readOnly && !activeTaskId && draft && message.id === grouped.at(-1)?.id
                          ? () =>
                              draft(
                                "Continue from the interrupted response, checking the retained results first."
                              )
                          : undefined
                      }
                      reason={message.status === "cancelled" ? "stopped" : "error"}
                    />
                  )}
                </article>
              );
            }}
          />
        </SelectionActions>
      </div>
    </References.Provider>
  );
}
