import { useCallback, useMemo, useRef, useState } from "react";

import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useNavigate } from "@tanstack/react-router";

import apiClient from "@/client";
import { UploadReview } from "@/components/datasets/upload-review";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import { Spinner } from "@/components/ui/spinner";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import type { useAssistantThread } from "@/hooks/use-assistant-thread";
import { invalidateDataset } from "@/hooks/use-datasets";
import { useGuestGate } from "@/hooks/use-guest-gate";
import { useDatasetUploads } from "@/hooks/use-uploads";
import { type MentionRange, serializeMentions } from "@/lib/entity-mentions";
import { errorMessage, notify } from "@/lib/notify";
import type { Cell, Dataset } from "@/openapi";
import { AssistantQueue } from "./assistant-queue";
import { answerKey, type ResultActions } from "./assistant-result";
import { AssistantTranscript, runningLabel } from "./assistant-transcript";
import {
  ATTACH_ACCEPT,
  AttachedData,
  AttachMenu,
  attachedCells,
  stripExtension,
} from "./attachments";
import { useGhostCompletion } from "./ghost-completion";
import { type LocalMention, MentionTextarea } from "./mention-textarea";
import { MessageLimit } from "./message-limit";
import {
  type AssistantEvent,
  type Interaction,
  MESSAGE_CHARS,
  type QuestionNode,
  type ResultNode,
} from "./types";

function* nodesOf(node: ResultNode): Generator<ResultNode> {
  yield node;
  if ("children" in node) for (const child of node.children) yield* nodesOf(child);
  if (node.type === "Tabs")
    for (const tab of node.tabs) for (const child of tab.children) yield* nodesOf(child);
}

/** The newest unanswered question with one text field: the composer can answer it. */
function openQuestion(events: AssistantEvent[], answered: ReadonlySet<string>) {
  for (const event of [...events].reverse()) {
    if (event.kind !== "tool_result" || !event.presentation) continue;
    const call = event.payload.call;
    for (const node of nodesOf(event.presentation.root))
      if (
        node.type === "Question" &&
        node.fields.length === 1 &&
        node.fields[0].type === "text" &&
        !answered.has(answerKey(call, node.id))
      )
        return { call, node: node as QuestionNode };
    return null;
  }
  return null;
}

function statusOf(assistant: ReturnType<typeof useAssistantThread>, stopping: boolean) {
  if (stopping) return "Stopping";
  // A queued message no turn took yet: no step runs.
  if (assistant.thread?.state === "idle") return "Queued";
  return runningLabel(assistant.events) ?? assistant.draft?.steps.at(-1) ?? "Thinking";
}

/** The draft with the added passage after it, unless that makes it too long. */
export function appendDraft(current: string, addition: string) {
  const combined = current.trim() ? `${current.trimEnd()}\n\n${addition}` : addition;
  return combined.length <= MESSAGE_CHARS ? combined : null;
}

const NO_CELLS: Cell[] = [];
const INPUT =
  "chat-composer-input block w-full resize-none border-0 bg-transparent px-1 py-1.5 outline-none placeholder:text-muted-foreground";

/** A record's conversation in the chat sidebar: the thread, then the composer. */
export function AssistantChat({
  assistant,
  projectId,
  cells = NO_CELLS,
  nodes,
  onNode,
  suggestions = [],
  label = "Chat",
  placeholder = "Ask about the experiment or describe a change…",
  readOnly,
  onAttach,
}: {
  assistant: ReturnType<typeof useAssistantThread>;
  projectId: string;
  cells?: Cell[];
  /** Records on the page the composer can mention with `@`. */
  nodes?: LocalMention[];
  /** Shows a mentioned record on the page. */
  onNode?: (id: string) => void;
  /** Endings the composer offers for the draft, the first for an empty one. */
  suggestions?: string[];
  label?: string;
  placeholder?: string;
  /** Why the conversation takes no message now. */
  readOnly?: string;
  /** Puts attached data into the record before the message goes; absent, nothing attaches. */
  onAttach?: (attached: { cell: string; name: string }[]) => Promise<void>;
}) {
  const navigate = useNavigate();
  const guard = useGuestGate();
  const textarea = useRef<HTMLTextAreaElement>(null);
  const [text, setText] = useState("");
  const [references, setReferences] = useState<MentionRange[]>([]);
  const [sent, setSent] = useState(0);
  const qc = useQueryClient();
  const upload = useDatasetUploads();
  const fileInput = useRef<HTMLInputElement>(null);
  const [datasets, setDatasets] = useState<Dataset[]>([]);
  const [landing, setLanding] = useState("");
  // One dataset per set of attached files, kept across a retried send.
  const uploaded = useRef<{ files: string; dataset: string } | null>(null);
  const uploading = upload.files.some((file) => file.status !== "ready" && file.status !== "error");
  const unreviewed = upload.files.some((file) => file.status !== "ready" || file.reviewed !== true);
  const ready = upload.files.filter((file) => file.status === "ready" && file.reviewed === true);
  const attaching = useMutation({
    mutationFn: async () => {
      const uploads = ready.map((file) => file.uploadId!);
      const key = uploads.join(",");
      if (uploads.length && uploaded.current?.files !== key) {
        const dataset = await apiClient.datasets.datasetsCreate({
          datasetCreateRequest: {
            name: stripExtension(ready[0].file.name) || "Untitled dataset",
            project: projectId,
            source: { uploads },
          },
        });
        uploaded.current = { dataset: dataset.id, files: key };
        invalidateDataset(qc);
      }
      const found = await attachedCells({
        datasets,
        onLanding: setLanding,
        signal: new AbortController().signal,
        uploaded: uploads.length ? uploaded.current?.dataset : undefined,
      });
      await onAttach?.(found);
      return found.map((item) => item.cell);
    },
    onSettled: () => setLanding(""),
  });
  const attached = datasets.length > 0 || upload.files.length > 0;
  // A retry of the same message is the same request; a changed message is a new one.
  const request = useRef<{ key: string; body: string } | null>(null);

  const { thread, events, send, stop } = assistant;
  const queue = thread?.queue ?? [];
  // Members share the conversation: a teammate's message carries their name.
  const participants = thread?.participants;
  const teammates = useMemo(
    () =>
      new Map((participants ?? []).filter((who) => !who.me).map((who) => [who.user, who.email])),
    [participants]
  );
  const active = (thread?.state ?? "idle") !== "idle" || queue.length > 0;
  const stopping = !!thread?.stopRequested || stop.isPending;
  const answered = useMemo(() => {
    const keys = new Set<string>();
    const add = (given: Interaction | null | undefined) =>
      given && keys.add(answerKey(given.call, given.id));
    for (const event of events) if (event.kind === "user") add(event.payload.interaction);
    for (const message of queue) add(message.interaction);
    return keys;
  }, [events, queue]);
  const question = useMemo(() => openQuestion(events, answered), [events, answered]);
  const answerHint = question?.node.fields[0].placeholder;
  const ghost = useGhostCompletion(text, setText, answerHint ? [answerHint] : suggestions);

  const deliver = (
    message: string,
    interaction?: Interaction,
    restore = false,
    onSent?: () => void,
    cells: string[] = []
  ) => {
    if (readOnly) return;
    const body = { cells, interaction, text: message };
    const signature = JSON.stringify(body);
    if (request.current?.body !== signature)
      request.current = { body: signature, key: crypto.randomUUID() };
    setSent((count) => count + 1);
    send.mutate(
      { ...body, requestKey: request.current.key },
      {
        // Only an untouched composer gets its text back.
        onError: () => restore && setText((current) => current || message),
        onSuccess: () => {
          request.current = null;
          onSent?.();
        },
      }
    );
  };
  const submit = guard(() => {
    const message = serializeMentions(text, references).trim();
    if (!message || send.isPending || stopping || readOnly) return;
    if (attached) {
      if (uploading || unreviewed || attaching.isPending) return;
      // The attachments join the record first; the message names their versions.
      attaching.mutate(undefined, {
        onSuccess: (cells) => {
          setText("");
          setReferences([]);
          setDatasets([]);
          upload.reset();
          uploaded.current = null;
          deliver(message, undefined, true, undefined, cells);
        },
      });
      return;
    }
    setText("");
    setReferences([]);
    const field = question?.node.fields[0].name;
    deliver(
      message,
      question && field
        ? { call: question.call, id: question.node.id, values: { [field]: message } }
        : undefined,
      true
    );
  });
  const draft = useCallback((addition: string) => {
    setText((current) => {
      const next = appendDraft(current, addition);
      if (next === null) {
        notify.info("The draft is too long to add this");
        return current;
      }
      return next;
    });
    requestAnimationFrame(() => {
      const field = textarea.current;
      field?.focus();
      field?.setSelectionRange(field.value.length, field.value.length);
    });
  }, []);
  // The transcript re-renders when its actions change: these read the newest handlers
  // through a ref, so a keystroke in the composer changes nothing it sees.
  const handlers = useRef({ deliver, guard });
  handlers.current = { deliver, guard };
  const threadId = thread?.id;
  const sending = send.isPending;
  // Its own identity: an image loads again whenever this function changes.
  const loadImage = useCallback(
    (name: string) =>
      apiClient.assistantThreads.assistantThreadsImagesRetrieve({ id: threadId!, name }),
    [threadId]
  );
  const actions: ResultActions = useMemo(
    () => ({
      answered,
      loadImage,
      onAnswer: (message, interaction, onSent) =>
        handlers.current.guard(() =>
          handlers.current.deliver(message, interaction, false, onSent)
        )(),
      onCell: (cell, dataset) =>
        void navigate({
          params: { datasetId: dataset },
          search: { cell, projectId },
          to: "/datasets/$datasetId",
        }),
      onTrain: (dataset) =>
        void navigate({ search: { datasetId: dataset, projectId, train: true }, to: "/training" }),
      sending,
    }),
    [answered, loadImage, navigate, projectId, sending]
  );
  const sendHint =
    readOnly ??
    (stopping
      ? "Wait for the run to stop"
      : attaching.isPending
        ? landing
          ? `Waiting for ${landing} to land`
          : "Attaching"
        : uploading
          ? "Uploading"
          : unreviewed
            ? "Review the attached files"
            : active
              ? "Queue a follow-up"
              : "Send message");

  return (
    <section aria-label={label} className="chat-surface flex min-h-0 flex-1 flex-col">
      <AssistantTranscript
        actions={actions}
        active={active}
        activity={active && !assistant.draft ? statusOf(assistant, stopping) : undefined}
        cells={cells}
        draft={assistant.draft}
        events={events}
        onDraft={readOnly ? undefined : draft}
        onNode={onNode}
        onSelectCell={() => {}}
        sent={sent}
        teammates={teammates}
      />
      {assistant.error && (
        <Alert className="mx-3 w-auto text-xs">
          {errorMessage(assistant.error, "The conversation is not available.")}
        </Alert>
      )}
      {onAttach && <UploadReview busy={attaching.isPending} upload={upload} />}
      {attaching.error && (
        <Alert className="mx-3 w-auto text-xs">{errorMessage(attaching.error)}</Alert>
      )}
      <div className="chat-composer-stack flex min-w-0 shrink-0 flex-col">
        {sending && (
          <div className="flex min-w-0 items-center gap-1.5 px-2 py-1 text-xs text-muted-foreground">
            <Spinner size="sm" />
            <span className="truncate" role="status">
              Sending message
            </span>
          </div>
        )}
        <AssistantQueue
          // A change in flight holds the revision the next one needs.
          disabled={stopping || assistant.changeQueued.isPending}
          messages={queue}
          onChange={guard((change) => assistant.changeQueued.mutate(change))}
          teammates={teammates}
        />
        <form
          aria-label="Message the assistant"
          className="chat-composer flex min-w-0 flex-col"
          onSubmit={(event) => {
            event.preventDefault();
            submit();
          }}
        >
          {onAttach && (
            <AttachedData
              datasets={datasets}
              locked={attaching.isPending}
              onRemoveDataset={(id) => setDatasets(datasets.filter((item) => item.id !== id))}
              upload={upload}
            />
          )}
          <div className="chat-composer-field relative min-h-0">
            {ghost.hint}
            <MentionTextarea
              {...ghost.inputProps}
              aria-label="Message"
              className={INPUT}
              disabled={!!readOnly}
              local={nodes}
              maxLength={MESSAGE_CHARS}
              onKeyDown={(event) => {
                const plain = !event.shiftKey && !event.altKey && !event.ctrlKey && !event.metaKey;
                if (event.nativeEvent.isComposing || !plain || event.key !== "Enter") return;
                event.preventDefault();
                submit();
              }}
              onReferencesChange={setReferences}
              onValueChange={setText}
              overlay={ghost.layer(INPUT)}
              placeholder={
                ghost.suffix
                  ? ""
                  : readOnly || answerHint || (active ? "Queue a follow-up…" : placeholder)
              }
              projectId={projectId}
              ref={textarea}
              references={references}
              rows={1}
              value={text}
            />
            {text.length >= MESSAGE_CHARS && <MessageLimit />}
          </div>
          <div className="chat-composer-footer flex min-w-0 items-center">
            {onAttach && !readOnly && (
              <>
                <input
                  accept={ATTACH_ACCEPT}
                  aria-label="Attach files to experiment"
                  className="hidden"
                  multiple
                  onChange={(event) => {
                    upload.add(Array.from(event.target.files ?? []));
                    event.target.value = "";
                  }}
                  ref={fileInput}
                  type="file"
                />
                <AttachMenu
                  disabled={stopping || attaching.isPending}
                  onFiles={guard(() => fileInput.current?.click())}
                  onToggle={(dataset) =>
                    setDatasets((held) =>
                      held.some((item) => item.id === dataset.id)
                        ? held.filter((item) => item.id !== dataset.id)
                        : [...held, dataset]
                    )
                  }
                  projectId={projectId}
                  selected={datasets}
                />
              </>
            )}
            {active && thread && (
              <Tooltip>
                <TooltipTrigger asChild>
                  <Button
                    aria-label={stopping ? "Stopping…" : "Stop"}
                    disabled={stopping}
                    onClick={guard(() => stop.mutate())}
                    size="icon-xs"
                    type="button"
                    variant="ghost"
                  >
                    {stopping ? <Spinner size="sm" /> : <Icon.stop />}
                  </Button>
                </TooltipTrigger>
                <TooltipContent>Stop run</TooltipContent>
              </Tooltip>
            )}
            <Tooltip>
              <TooltipTrigger asChild>
                <span>
                  <Button
                    aria-label={active ? "Queue" : "Send"}
                    disabled={
                      sending ||
                      stopping ||
                      !!readOnly ||
                      !text.trim() ||
                      (attached && (uploading || unreviewed || attaching.isPending))
                    }
                    size="icon-sm"
                    type="submit"
                    variant="send"
                  >
                    {sending ? <Spinner size="sm" /> : <Icon.send />}
                  </Button>
                </span>
              </TooltipTrigger>
              <TooltipContent>{sendHint}</TooltipContent>
            </Tooltip>
          </div>
        </form>
      </div>
    </section>
  );
}
