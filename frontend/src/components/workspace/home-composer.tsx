import { type Ref, useEffect, useImperativeHandle, useRef, useState } from "react";

import { useMutation, useQueryClient } from "@tanstack/react-query";
import { AnimatePresence } from "motion/react";

import apiClient from "@/client";
import { MentionTextarea } from "@/components/assistant/mention-textarea";
import { MessageLimit } from "@/components/assistant/message-limit";
import { MESSAGE_CHARS } from "@/components/assistant/types";
import { Attachment } from "@/components/datasets/attachment";
import { UploadReview } from "@/components/datasets/upload-review";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Icon } from "@/components/ui/icons";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { Spinner } from "@/components/ui/spinner";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import {
  activeCellOf,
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

const ACCEPT =
  ".csv,.tsv,.json,.jsonl,.ndjson,.parquet,.xlsx,.gz,.pdf,.docx,.md,.txt,.png,.jpg,.jpeg,.webp";
// The API takes 20 dataset versions with a message.
const MAX_DATASETS = 20;
// An attached file lands before the experiment starts with it; past this the send fails.
const LANDING_SECONDS = 600;
const stripExtension = (name: string) => name.replace(/(\.[a-z0-9]+){1,2}$/i, "");

export interface ComposerDraft {
  prompt: string;
  datasetId?: string;
  attach?: boolean;
}
export interface ComposerHandle {
  compose: (draft: ComposerDraft) => void;
}

function AttachMenu({
  projectId,
  selected,
  disabled,
  onFiles,
  onToggle,
}: {
  projectId: string;
  selected: Dataset[];
  disabled: boolean;
  onFiles: () => void;
  onToggle: (dataset: Dataset) => void;
}) {
  const [open, setOpen] = useState(false);
  const [view, setView] = useState<"actions" | "datasets">("actions");
  const [search, setSearch] = useState("");
  const query = useProjectDatasetsQuery(projectId);
  const options = (query.data ?? []).filter((dataset) =>
    datasetDisplayName(dataset).toLowerCase().includes(search.toLowerCase())
  );
  const row =
    "flex h-7 w-full items-center gap-1.5 rounded-sm px-2 text-left text-xs hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:opacity-50";
  return (
    <Popover
      onOpenChange={(next) => {
        setOpen(next);
        if (!next) {
          setView("actions");
          setSearch("");
        }
      }}
      open={open}
    >
      <PopoverTrigger asChild>
        <Button
          aria-label="Add attachment"
          disabled={disabled}
          size="icon-sm"
          type="button"
          variant="ghost"
        >
          <Icon.add />
        </Button>
      </PopoverTrigger>
      <PopoverContent
        align="start"
        className={view === "actions" ? "w-56 p-1" : "w-80 p-2"}
        side="top"
      >
        {view === "actions" ? (
          <div className="space-y-0.5">
            <button
              className={row}
              onClick={() => {
                setOpen(false);
                onFiles();
              }}
              type="button"
            >
              <Icon.file className="size-4 text-muted-foreground" /> Attach files
            </button>
            <button className={row} onClick={() => setView("datasets")} type="button">
              <Icon.dataset className="size-4 text-cat-2" /> Existing dataset
              <Icon.chevronRight className="ml-auto size-4 text-muted-foreground" />
            </button>
          </div>
        ) : (
          <>
            <div className="mb-2 flex items-center gap-2">
              <Button
                aria-label="Back to attachment options"
                onClick={() => setView("actions")}
                size="icon-xs"
                variant="ghost"
              >
                <Icon.back />
              </Button>
              <span className="text-xs">Existing datasets</span>
            </div>
            <input
              aria-label="Search datasets"
              className="mb-2 w-full rounded-sm border border-border bg-card px-2 py-1.5 text-xs"
              onChange={(event) => setSearch(event.target.value)}
              placeholder="Search datasets…"
              value={search}
            />
            <div className="max-h-64 overflow-y-auto">
              {options.map((dataset) => {
                const attached = selected.some((item) => item.id === dataset.id);
                return (
                  <button
                    aria-pressed={attached}
                    className={row}
                    disabled={disabled || !dataset.activeCell}
                    key={dataset.id}
                    onClick={() => onToggle(dataset)}
                    type="button"
                  >
                    <Icon.dataset className="size-4 shrink-0 text-cat-2" />
                    <span className="min-w-0 flex-1 truncate">{datasetDisplayName(dataset)}</span>
                    {attached && <Icon.success className="size-4 shrink-0 text-success" />}
                  </button>
                );
              })}
              {query.isError ? (
                <p className="p-2 text-xs text-destructive">Datasets could not be loaded.</p>
              ) : (
                !options.length && (
                  <p className="p-2 text-xs text-muted-foreground">
                    {query.isPending
                      ? "Loading datasets…"
                      : search
                        ? "No matching datasets"
                        : "No datasets"}
                  </p>
                )
              )}
            </div>
          </>
        )}
      </PopoverContent>
    </Popover>
  );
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
      const signal = lifetime.current.signal;
      const ids = [
        ...new Set([step.dataset, ...datasets.map((dataset) => dataset.id)].filter(Boolean)),
      ];
      const readyCell = (dataset: Dataset) => {
        const cell = activeCellOf(dataset);
        if (dataset.state === "error" || !cell)
          throw new Error(
            "The attached data has no ready version. Check its import before sending."
          );
        return cell.id;
      };
      const cells = await Promise.all(
        ids.map(async (id) => {
          const deadline = Date.now() + LANDING_SECONDS * 1000;
          let dataset = await apiClient.datasets.datasetsRetrieve({ id: id! }, { signal });
          while (dataset.state === "landing") {
            if (Date.now() > deadline)
              throw new Error(
                `${datasetDisplayName(dataset)} is still landing. Send again once it lands.`
              );
            setLanding(datasetDisplayName(dataset));
            await new Promise((resolve) => window.setTimeout(resolve, 1000));
            signal.throwIfAborted();
            dataset = await apiClient.datasets.datasetsRetrieve({ id: id! }, { signal });
          }
          if (id !== step.dataset) return [readyCell(dataset)];
          // Files with other columns, and each workbook sheet, landed as datasets of their
          // own in the same publication; each becomes its own Data stage.
          const groups =
            (dataset.sourceSpec as { column_groups?: { dataset: string }[] }).column_groups ?? [];
          const others = await Promise.all(
            groups
              .filter((group) => group.dataset !== id)
              .map(async (group) =>
                readyCell(
                  await apiClient.datasets.datasetsRetrieve({ id: group.dataset }, { signal })
                )
              )
          );
          return [readyCell(dataset), ...others];
        })
      ).then((found) => found.flat());
      setLanding("");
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
        {(datasets.length > 0 || upload.files.length > 0) && (
          <ul
            aria-label="Attached data"
            className="flex min-w-0 items-center gap-1.5 overflow-x-auto px-2 pt-2 pb-1"
          >
            {datasets.map((dataset) => (
              <li
                className="flex h-9 w-44 shrink-0 items-center gap-1 rounded-md border border-border bg-card pr-1 pl-1.5 text-xs leading-4"
                key={dataset.id}
              >
                <span className="grid size-6 shrink-0 place-items-center rounded-sm bg-cat-2/15 text-cat-2">
                  <Icon.dataset className="size-4" />
                </span>
                <span className="min-w-0 flex-1">
                  <span className="block truncate">{datasetDisplayName(dataset)}</span>
                  <span className="block truncate text-muted-foreground">
                    Dataset · {dataset.rows.toLocaleString()} rows
                  </span>
                </span>
                <Button
                  aria-label={`Remove ${datasetDisplayName(dataset)}`}
                  disabled={locked}
                  onClick={() => setDatasets(datasets.filter((item) => item.id !== dataset.id))}
                  size="icon-xs"
                  type="button"
                  variant="ghost"
                >
                  <Icon.close />
                </Button>
              </li>
            ))}
            <AnimatePresence initial={false}>
              {upload.files.map((entry) => (
                <Attachment
                  compact
                  disabled={locked}
                  entry={entry}
                  key={entry.id}
                  onPreview={() => upload.setPreviewId(entry.id)}
                  onRemove={() => upload.remove(entry.id)}
                  onRetry={() => upload.retry(entry)}
                />
              ))}
            </AnimatePresence>
          </ul>
        )}
        <div className="grid min-w-0 grid-cols-[auto_minmax(0,1fr)_auto] items-end gap-2 p-2">
          <input
            accept={ACCEPT}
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
