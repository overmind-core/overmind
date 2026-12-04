import { type Ref, useEffect, useImperativeHandle, useRef, useState } from "react";

import { useMutation, useQueryClient } from "@tanstack/react-query";

import apiClient from "@/client";
import {
  ATTACH_ACCEPT,
  AttachedData,
  AttachMenu,
  attachedCells,
  stripExtension,
} from "@/components/assistant/attachments";
import { MentionTextarea } from "@/components/assistant/mention-textarea";
import { MessageLimit } from "@/components/assistant/message-limit";
import { MESSAGE_CHARS } from "@/components/assistant/types";
import { UploadReview } from "@/components/datasets/upload-review";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Icon } from "@/components/ui/icons";
import { Spinner } from "@/components/ui/spinner";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import {
  datasetDisplayName,
  invalidateDataset,
  useProjectDatasetsQuery,
} from "@/hooks/use-datasets";
import { experimentsKey } from "@/hooks/use-experiments";
import { useGuestGate } from "@/hooks/use-guest-gate";
import { useDatasetUploads } from "@/hooks/use-uploads";
import { type MentionRange, serializeMentions } from "@/lib/entity-mentions";
import { errorMessage } from "@/lib/notify";
import type { Dataset } from "@/openapi";

// The API takes 20 dataset versions with a message.
const MAX_DATASETS = 20;

export interface ComposerDraft {
  prompt: string;
  datasetId?: string;
  attach?: boolean;
}
export interface ComposerHandle {
  compose: (draft: ComposerDraft) => void;
}

/** Home's composer: a message, attached files or datasets, and @ mentions. Sending creates
 *  an experiment whose agent starts on the message. A retry of the same request repeats
 *  nothing; a changed request is a new one. */
export function HomeComposer({
  ref,
  projectId,
  onStarted,
}: {
  ref?: Ref<ComposerHandle>;
  projectId: string;
  onStarted: (experimentId: string) => void;
}) {
  const qc = useQueryClient();
  const guard = useGuestGate();
  const upload = useDatasetUploads();
  const fileInput = useRef<HTMLInputElement>(null);
  const field = useRef<HTMLTextAreaElement>(null);
  const [text, setText] = useState("");
  const [references, setReferences] = useState<MentionRange[]>([]);
  const [datasets, setDatasets] = useState<Dataset[]>([]);
  const [landing, setLanding] = useState("");
  // Dataset mentions still being looked up; a send waits for them.
  const [resolving, setResolving] = useState(0);
  const lifetime = useRef(new AbortController());
  useEffect(() => {
    const controller = new AbortController();
    lifetime.current = controller;
    return () => controller.abort();
  }, []);
  const progress = useRef<{ request: string; key: string; dataset?: string }>(null);
  const project = useProjectDatasetsQuery(projectId);
  useImperativeHandle(ref, () => ({
    compose: (draft) => {
      if (start.isPending) return;
      setText(draft.prompt);
      setReferences([]);
      const dataset = project.data?.find((item) => item.id === draft.datasetId);
      if (dataset) setDatasets([dataset]);
      if (draft.attach) fileInput.current?.click();
      else field.current?.focus();
    },
  }));

  const uploading = upload.files.some((file) => file.status !== "ready" && file.status !== "error");
  const unreviewed = upload.files.some((file) => file.status !== "ready" || file.reviewed !== true);
  const ready = upload.files.filter((file) => file.status === "ready" && file.reviewed === true);
  const start = useMutation({
    mutationFn: async ({ message, name }: { message: string; name: string }) => {
      const uploads = ready.map((file) => file.uploadId!);
      const request = JSON.stringify([message, uploads, datasets.map((dataset) => dataset.id)]);
      if (progress.current?.request !== request)
        progress.current = { key: crypto.randomUUID(), request };
      const step = progress.current;
      if (uploads.length && !step.dataset) {
        step.dataset = (
          await apiClient.datasets.datasetsCreate({
            datasetCreateRequest: {
              name: stripExtension(ready[0].file.name) || "Untitled dataset",
              project: projectId,
              source: { uploads },
            },
          })
        ).id;
        invalidateDataset(qc);
      }
      const attached = await attachedCells({
        datasets,
        onLanding: setLanding,
        signal: lifetime.current.signal,
        uploaded: step.dataset,
      });
      const cells = attached.map((item) => item.cell);
      // The upload's sets of columns are known only once it lands.
      if (cells.length > MAX_DATASETS)
        throw new Error(
          `The attached data is ${cells.length} datasets. A message takes at most ${MAX_DATASETS}.`
        );
      const experiment = await apiClient.experiments.experimentsCreate({
        experimentCreateRequest: { cells, message, name, project: projectId, requestKey: step.key },
      });
      return experiment.id;
    },
    onSettled: () => setLanding(""),
  });

  const locked = start.isPending;
  const attaching = resolving > 0;
  const tooMany = datasets.length + (ready.length ? 1 : 0) > MAX_DATASETS;
  // Data with no message lands in a new experiment without an agent turn.
  const empty = !text.trim() && !ready.length && !datasets.length;
  const sendHint = locked
    ? landing
      ? `Waiting for ${landing} to land`
      : "Starting"
    : uploading
      ? "Uploading"
      : unreviewed
        ? "Review the attached files"
        : attaching
          ? "Attaching"
          : tooMany
            ? `At most ${MAX_DATASETS} datasets`
            : empty
              ? "No message"
              : text.trim()
                ? "Send"
                : "Add data";
  const submit = guard(() => {
    if (locked || uploading || unreviewed || attaching || tooMany || empty) return;
    // The name reads as typed; the message carries each mention's link.
    const name =
      text.trim().split("\n")[0].slice(0, 120) ||
      (ready.length ? stripExtension(ready[0].file.name) : datasetDisplayName(datasets[0]));
    start.mutate(
      { message: serializeMentions(text, references).trim(), name },
      {
        onSuccess: (id) => {
          void qc.invalidateQueries({ queryKey: experimentsKey(projectId) });
          setText("");
          setReferences([]);
          setDatasets([]);
          upload.reset();
          progress.current = null;
          onStarted(id);
        },
      }
    );
  });
  const addFiles = guard((files: File[]) => upload.add(files));
  return (
    <Card className="assistant-surface assistant-composer w-full p-1.5">
      <UploadReview busy={locked} upload={upload} />
      <form
        aria-label="Start an experiment"
        className="assistant-chat-inner overflow-hidden border border-border/70 bg-muted"
        onDragOver={(event) => event.preventDefault()}
        onDrop={(event) => {
          event.preventDefault();
          addFiles(Array.from(event.dataTransfer.files));
        }}
        onSubmit={(event) => {
          event.preventDefault();
          submit();
        }}
      >
        <AttachedData
          datasets={datasets}
          locked={locked}
          onRemoveDataset={(id) => setDatasets(datasets.filter((item) => item.id !== id))}
          upload={upload}
        />
        <div className="grid min-w-0 grid-cols-[auto_minmax(0,1fr)_auto] items-end gap-2 p-2">
          <input
            accept={ATTACH_ACCEPT}
            aria-label="Attach dataset files"
            className="hidden"
            multiple
            onChange={(event) => {
              addFiles(Array.from(event.target.files ?? []));
              event.target.value = "";
            }}
            ref={fileInput}
            type="file"
          />
          <AttachMenu
            disabled={locked}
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
          <MentionTextarea
            aria-label="What do you want to work on?"
            className="block max-h-52 min-h-7 w-full resize-none border-0 bg-transparent px-1 py-1.5 text-xs leading-4 outline-none placeholder:text-muted-foreground"
            disabled={locked}
            enterKeyHint="send"
            id="assistant-intent"
            maxLength={MESSAGE_CHARS}
            onKeyDown={(event) => {
              if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing) {
                event.preventDefault();
                submit();
              }
            }}
            onMention={guard(async (entity) => {
              if (entity.group !== "Datasets") return;
              const attach = (dataset: Dataset) =>
                setDatasets((held) =>
                  held.some((item) => item.id === dataset.id) ? held : [...held, dataset]
                );
              const listed = project.data?.find((item) => item.id === entity.id);
              if (listed) return attach(listed);
              setResolving((count) => count + 1);
              try {
                attach(await apiClient.datasets.datasetsRetrieve({ id: entity.id }));
              } finally {
                setResolving((count) => count - 1);
              }
            })}
            onPaste={(event) => {
              if (event.clipboardData.files.length) {
                event.preventDefault();
                addFiles(Array.from(event.clipboardData.files));
              }
            }}
            onReferencesChange={setReferences}
            onValueChange={setText}
            placeholder="What do you want to work on?"
            projectId={projectId}
            ref={field}
            references={references}
            rows={1}
            value={text}
          />
          <Tooltip>
            <TooltipTrigger asChild>
              <span className="inline-flex">
                <Button
                  aria-label="Send"
                  disabled={locked || uploading || unreviewed || attaching || tooMany || empty}
                  size="icon-sm"
                  type="submit"
                  variant="secondary"
                >
                  {locked || uploading || attaching ? <Spinner size="sm" /> : <Icon.send />}
                </Button>
              </span>
            </TooltipTrigger>
            <TooltipContent>{sendHint}</TooltipContent>
          </Tooltip>
        </div>
        {text.length >= MESSAGE_CHARS && <MessageLimit />}
        {start.error && (
          <div className="px-3 pb-2">
            <Alert variant="destructive">
              {errorMessage(start.error, "Could not start the experiment.")}
            </Alert>
          </div>
        )}
      </form>
    </Card>
  );
}
