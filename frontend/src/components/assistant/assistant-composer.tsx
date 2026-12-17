import {
  type ReactNode,
  type Ref,
  useEffect,
  useImperativeHandle,
  useMemo,
  useRef,
  useState,
} from "react";

import { useMutation, useQueryClient } from "@tanstack/react-query";
import { motion, useReducedMotion } from "motion/react";

import apiClient from "@/client";
import { IMPORT_ACCEPT } from "@/components/ai-components/file-import";
import { PromptInput as PromptFrame } from "@/components/ai-components/prompt-input";
import { UploadReview } from "@/components/datasets/upload-review";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import { Spinner } from "@/components/ui/spinner";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { activeCellOf, datasetDisplayName, invalidateDataset } from "@/hooks/use-datasets";
import { useGuestGate } from "@/hooks/use-guest-gate";
import { useMentionEntities } from "@/hooks/use-mention-entities";
import { useDatasetUploads } from "@/hooks/use-uploads";
import {
  editMentionRanges,
  type MentionEntity,
  type MentionRange,
  matchMentions,
  serializeMentions,
} from "@/lib/entity-mentions";
import { errorMessage } from "@/lib/notify";
import { cn } from "@/lib/utils";
import type { Dataset } from "@/openapi";
import { AttachmentsTray } from "./attachments-tray";
import { ComposerAttachmentsMenu } from "./composer-attachments-menu";
import { MentionPreview, SourceChoices } from "./mention-preview";
import { MessageLimit } from "./message-limit";
import { PromptInput } from "./prompt-input";
import { MESSAGE_CHARS } from "./types";

const ACCEPT = IMPORT_ACCEPT;
const stripExtension = (name: string) => name.replace(/(\.[a-z0-9]+){1,2}$/i, "");

const MAX_REFERENCES = 30;

export interface ComposerDraft {
  datasetId?: string;
  prompt: string;
  attach?: boolean;
}
export interface ComposerHandle {
  compose: (draft: ComposerDraft) => void;
}

export function AssistantComposer({
  ref,
  projectId,
  datasets,
  inventory,
  onRemoveDataset,
  onAddDataset,
  onMentionAgent,
  banner,
  onStarted,
  sendMessage,
  placeholder = "What do you want to work on?",
}: {
  ref?: Ref<ComposerHandle>;
  projectId: string;
  datasets: Dataset[];
  inventory?: Dataset[];
  onRemoveDataset: (id: string) => void;
  onAddDataset: (dataset: Dataset) => void;
  onMentionAgent?: (agent: MentionEntity | null) => void;
  banner?: ReactNode;
  onStarted: (experimentId: string) => void;
  placeholder?: string;
  sendMessage?: (message: string, sources: string[]) => Promise<string>;
}) {
  const qc = useQueryClient();
  const lifetime = useRef(new AbortController());
  useEffect(() => {
    const controller = new AbortController();
    lifetime.current = controller;
    return () => controller.abort();
  }, []);
  const guard = useGuestGate();
  const upload = useDatasetUploads();
  const editor = useRef<HTMLTextAreaElement>(null);
  const fileInput = useRef<HTMLInputElement>(null);
  const [text, setText] = useState("");
  useImperativeHandle(ref, () => ({
    compose: (draft) => {
      if (start.isPending) return;
      setText(draft.prompt);
      setExplicit([]);
      setIgnored([]);
      if (draft.attach) fileInput.current?.click();
      else editor.current?.focus();
    },
  }));
  const [explicit, setExplicit] = useState<MentionRange[]>([]);
  const [ignored, setIgnored] = useState<MentionRange[]>([]);
  const lookup = useMentionEntities(
    projectId,
    inventory && /(?:^|\s)[^@/\s]/.test(text) ? "" : null,
    null,
    true
  );
  const datasetSources = useMemo(
    () =>
      (inventory ?? []).map((d) => ({
        description: [
          d.activeVersion,
          d.rows != null ? `${d.rows.toLocaleString()} rows` : null,
          d.updatedAt?.toLocaleDateString(),
        ]
          .filter(Boolean)
          .join(" · "),
        group: "Datasets" as const,
        href: `/datasets/${d.id}?projectId=${projectId}`,
        id: d.id,
        label: datasetDisplayName(d),
      })),
    [inventory, projectId]
  );
  const { ranges: references, choice } = matchMentions(
    text,
    [...datasetSources, ...lookup.sections.flatMap((section) => section.items)],
    explicit,
    ignored
  );
  const [highlight, setHighlight] = useState(0);
  const highlighted = choice && highlight < choice.options.length ? highlight : 0;
  const choose = (entity?: MentionEntity) => {
    if (!choice) return;
    const range = { end: choice.end, entity: entity ?? choice.options[0], start: choice.start };
    if (entity) setExplicit([...explicit, range].sort((a, b) => a.start - b.start));
    else setIgnored([...ignored, range]);
    setHighlight(0);
    editor.current?.focus({ preventScroll: true });
  };
  const entities = Array.from(new Map(references.map((r) => [r.entity.href, r.entity])).values());
  const datasetIds = Array.from(
    new Set([
      ...datasets.map((d) => d.id),
      ...entities.filter((e) => e.group === "Datasets").map((e) => e.id),
    ])
  );
  const changeReferences = (next: MentionRange[]) => {
    const agent = explicit.filter((r) => r.entity.group === "Agents").at(-1);
    if (agent && !next.some((r) => r.entity === agent.entity)) onMentionAgent?.(null);
    setExplicit(next.filter((r) => !r.automatic));
  };
  const [expanded, setExpanded] = useState(false);
  const reduce = useReducedMotion();
  const [dragging, setDragging] = useState(false);
  const progress = useRef<{ request: string; key: string; dataset?: string }>(null);

  const uploading = upload.files.some((file) => file.status !== "ready" && file.status !== "error");
  const unreviewed = upload.files.some((file) => file.reviewed !== true || file.status !== "ready");
  const ready = upload.files.filter((file) => file.status === "ready" && file.reviewed === true);
  const start = useMutation({
    mutationFn: async () => {
      const message = serializeMentions(text, references).trim();
      if (unreviewed) throw new Error("Review the attached files before sending.");
      const uploads = ready.map((file) => file.uploadId!);
      const request = JSON.stringify([message, uploads, datasetIds]);
      if (progress.current?.request !== request)
        progress.current = { key: crypto.randomUUID(), request };
      const step = progress.current;
      if (!step.dataset && (uploads.length > 0 || datasetIds.length > 0)) {
        step.dataset = uploads.length
          ? (
              await apiClient.datasets.datasetsCreate({
                datasetCreateRequest: {
                  name: stripExtension(ready[0].file.name) || "Untitled dataset",
                  project: projectId,
                  source: { uploads },
                },
              })
            ).id
          : datasetIds[0];
        invalidateDataset(qc);
      }
      const identifiers = Array.from(
        new Set([step.dataset, ...datasetIds].filter((id): id is string => !!id))
      );
      const sources = await Promise.all(
        identifiers.map(async (id) => {
          const signal = lifetime.current.signal;
          let dataset = await apiClient.datasets.datasetsRetrieve({ id }, { signal });
          while (dataset.state === "landing") {
            await new Promise((resolve) => window.setTimeout(resolve, 1000));
            signal.throwIfAborted();
            dataset = await apiClient.datasets.datasetsRetrieve({ id }, { signal });
          }
          const cell = activeCellOf(dataset);
          if (dataset.state === "error" || !cell)
            throw new Error(
              "The attached data has no ready version. Check its import before sending."
            );
          return cell.id;
        })
      );
      if (!sendMessage) throw new Error("Agent request handler unavailable.");
      const versions = new Map(identifiers.map((id, index) => [id, sources[index]]));
      const linked = new Set<string>();
      const pinned = references.map((range) => {
        const { entity } = range;
        const cell = entity.group === "Datasets" && versions.get(entity.id);
        if (!cell) return range;
        linked.add(cell);
        const href = `${entity.href}&cell=${encodeURIComponent(cell)}`;
        return { ...range, entity: { ...entity, href } };
      });
      return sendMessage(
        serializeMentions(text, pinned).trim(),
        sources.filter((id) => !linked.has(id))
      );
    },
  });

  const locked = start.isPending;
  const tooMany = datasetIds.length + (ready.length > 0 ? 1 : 0) > MAX_REFERENCES;
  const sendHint = locked
    ? "Starting"
    : uploading
      ? "Uploading"
      : unreviewed
        ? "Review the attached files"
        : tooMany
          ? `At most ${MAX_REFERENCES} datasets`
          : !text.trim()
            ? "No message"
            : "Send";
  const submit = guard(() => {
    if (locked || uploading || unreviewed || tooMany || !text.trim()) return;
    // Called only while this page is mounted: a start that ends later moves nobody.
    start.mutate(undefined, { onSuccess: onStarted });
  });
  const addFiles = guard((files: File[]) => upload.add(files));

  return (
    <div className="assistant-surface assistant-composer w-full">
      <UploadReview busy={locked} upload={upload} />
      <PromptFrame
        aria-label="Start with the assistant"
        className="assistant-chat-inner bg-muted data-[dragging=true]:border-ring"
        data-dragging={dragging}
        onDragLeave={() => setDragging(false)}
        onDragOver={(event) => {
          event.preventDefault();
          setDragging(true);
        }}
        onDrop={(event) => {
          event.preventDefault();
          setDragging(false);
          addFiles(Array.from(event.dataTransfer.files));
        }}
        onSubmit={(event) => {
          event.preventDefault();
          submit();
        }}
      >
        {banner}
        <AttachmentsTray
          datasets={datasets}
          files={upload.files}
          locked={locked}
          onPreviewFile={upload.setPreviewId}
          onRemoveDataset={onRemoveDataset}
          onRemoveFile={upload.remove}
          onRetryFile={upload.retry}
        />
        {text.length >= MESSAGE_CHARS && <MessageLimit />}
        {start.error && (
          <div className="flex items-center gap-2 px-3 pb-2">
            <Alert className="w-auto flex-1">
              {errorMessage(start.error, "The request could not be started.")}
            </Alert>
            <Button onClick={submit} size="xs" type="button" variant="secondary">
              Retry
            </Button>
          </div>
        )}
        <motion.div
          className={cn(
            "relative grid min-w-0 gap-2 p-2.5",
            expanded
              ? "grid-cols-[minmax(0,1fr)_auto_auto] items-end"
              : "grid-cols-[auto_minmax(0,1fr)_auto] items-center"
          )}
          data-prompt-row
          layout={reduce ? false : "size"}
          transition={{ duration: reduce ? 0 : 0.22, ease: [0.22, 1, 0.36, 1] }}
        >
          <input
            accept={ACCEPT}
            aria-label="Attach dataset files"
            className="hidden"
            disabled={locked}
            multiple
            onChange={(event) => {
              addFiles(Array.from(event.target.files ?? []));
              event.target.value = "";
            }}
            ref={fileInput}
            type="file"
          />
          <div
            className={cn("w-7", expanded ? "col-start-1 row-start-2" : "col-start-1 row-start-1")}
            data-composer-action
          >
            <ComposerAttachmentsMenu
              disabled={locked}
              onAdd={guard(onAddDataset)}
              onFiles={guard(() => fileInput.current?.click())}
              onRemove={onRemoveDataset}
              projectId={projectId}
              selected={datasets}
            />
          </div>
          <PromptInput
            aria-label={placeholder}
            containerClassName={
              expanded ? "col-span-3 col-start-1 row-start-1" : "col-start-2 row-start-1"
            }
            disabled={locked}
            id="assistant-intent"
            maxLength={MESSAGE_CHARS}
            onExpandedChange={setExpanded}
            onKeyDown={(event) => {
              if (event.nativeEvent.isComposing || event.shiftKey) return;
              if (choice && ["ArrowDown", "ArrowUp", "Escape"].includes(event.key)) {
                event.preventDefault();
                event.stopPropagation();
                if (event.key === "Escape") choose();
                else
                  setHighlight(
                    (highlighted + (event.key === "ArrowDown" ? 1 : -1) + choice.options.length) %
                      choice.options.length
                  );
                return;
              }
              if (event.key !== "Enter") return;
              event.preventDefault();
              event.stopPropagation();
              if (event.repeat) return;
              if (choice) return choose(choice.options[highlighted]);
              const { selectionStart, selectionEnd } = event.currentTarget;
              const match = references.find(
                (r) => r.automatic && r.end === selectionStart && selectionStart === selectionEnd
              );
              if (match) {
                setExplicit(
                  [...explicit, { ...match, automatic: false }].sort((a, b) => a.start - b.start)
                );
                return;
              }
              submit();
            }}
            onMention={guard((entity) => {
              if (entity.group === "Agents") onMentionAgent?.(entity);
            })}
            onPaste={(event) => {
              if (event.clipboardData.files.length) {
                event.preventDefault();
                addFiles(Array.from(event.clipboardData.files));
              }
            }}
            onReferencesChange={changeReferences}
            onValueChange={(next) => {
              setHighlight(0);
              setIgnored(editMentionRanges(text, next, ignored));
              setText(next);
            }}
            placeholder={placeholder}
            projectId={projectId}
            ref={editor}
            references={references}
            value={text}
          />
          <Tooltip>
            <TooltipTrigger asChild>
              <span
                className={cn(
                  "inline-flex w-7",
                  expanded ? "col-start-3 row-start-2" : "col-start-3 row-start-1"
                )}
                data-composer-action
              >
                <Button
                  aria-label="Send"
                  disabled={locked || uploading || unreviewed || tooMany || !text.trim()}
                  size="icon-sm"
                  type="submit"
                  variant="send"
                >
                  {locked || uploading ? <Spinner size="sm" /> : <Icon.send />}
                </Button>
              </span>
            </TooltipTrigger>
            <TooltipContent>{sendHint}</TooltipContent>
          </Tooltip>
        </motion.div>
      </PromptFrame>
      {choice && (
        <SourceChoices
          choice={choice}
          highlighted={highlighted}
          locked={locked}
          onChoose={choose}
        />
      )}
      <MentionPreview entities={entities} locked={locked} />
    </div>
  );
}
