import { useEffect, useRef, useState } from "react";

import {
  AssistantRuntimeProvider,
  ComposerPrimitive,
  type ThreadMessageLike,
  useExternalStoreRuntime,
} from "@assistant-ui/react";
import { useMutation, useQueryClient } from "@tanstack/react-query";

import api from "@/client";
import { Attachment } from "@/components/datasets/attachment";
import { UploadReview } from "@/components/datasets/upload-review";
import { WorkshopPrompt } from "@/components/datasets/workshop-prompt";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { Spinner } from "@/components/ui/spinner";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import {
  activeCellOf,
  datasetDisplayName,
  invalidateDataset,
  useCreateDatasetMutation,
  useDatasetQuery,
} from "@/hooks/use-datasets";
import { useGuestGate } from "@/hooks/use-guest-gate";
import { useDatasetUploads } from "@/hooks/use-uploads";
import { errorMessage } from "@/lib/notify";
import type { Dataset, WorkshopStartRequest } from "@/openapi";

type Submission = Omit<WorkshopStartRequest, "project">;

export function WorkshopComposer({
  projectId,
  onStarted,
  datasets = [],
  onRemoveDataset,
  onLockedChange,
}: {
  projectId: string;
  onStarted: (datasetId: string) => void;
  datasets?: Dataset[];
  onRemoveDataset?: (datasetId: string) => void;
  onLockedChange?: (locked: boolean) => void;
}) {
  const [dragging, setDragging] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [submission, setSubmission] = useState<Submission | null>(null);
  const fileInput = useRef<HTMLInputElement>(null);
  const attachments = useRef<HTMLUListElement>(null);
  const startRequested = useRef(false);
  const sending = useRef(false);
  const upload = useDatasetUploads();
  const create = useCreateDatasetMutation();
  const source = useDatasetQuery(submission?.dataset);
  const sourceCell = activeCellOf(source.data)?.id;
  // A selection lands as a new dataset; sources it could not stack are datasets beside it.
  const separateSources: { dataset: string }[] = datasets.some(
    (dataset) => dataset.id === source.data?.id
  )
    ? []
    : (source.data?.sourceSpec?.separate_sources ?? []);
  const qc = useQueryClient();
  const guard = useGuestGate();
  const start = useMutation({
    mutationFn: (request: Submission) =>
      api.workshopTasks.workshopTasksCreate({
        workshopStartRequest: { ...request, project: projectId },
      }),
    onSuccess: (task, request) => {
      invalidateDataset(qc, request.dataset);
      qc.setQueryData(["workshop-agent", projectId, request.dataset], { tasks: [task] });
      onStarted(request.dataset);
    },
  });
  const startTask = start.mutate;
  useEffect(() => {
    if (!submission || !sourceCell || source.data?.state === "landing") return;
    if (startRequested.current || source.data?.state === "error") return;
    startRequested.current = true;
    startTask({
      ...submission,
      contextDatasets: separateSources.map((separate) => separate.dataset),
    });
  }, [submission, sourceCell, source.data?.state, separateSources, startTask]);

  const attachmentCount = upload.files.length + datasets.length;
  useEffect(() => {
    if (attachmentCount) {
      attachments.current?.scrollTo({
        behavior: window.matchMedia("(prefers-reduced-motion: reduce)").matches
          ? "instant"
          : "smooth",
        left: attachments.current.scrollWidth,
      });
    }
  }, [attachmentCount]);

  const locked = create.isPending || !!submission;
  useEffect(() => onLockedChange?.(locked), [locked, onLockedChange]);
  const uploading = upload.files.some((file) => !["ready", "error"].includes(file.status));
  const ready =
    attachmentCount > 0 &&
    datasets.length <= 100 &&
    datasets.every((dataset) => !!dataset.activeVersion) &&
    upload.files.every((file) => file.status === "ready" && file.reviewed === true);
  const sendDisabled = !ready || locked;
  const sendHint =
    attachmentCount === 0
      ? "Attach data before sending."
      : datasets.length > 100
        ? "Attach up to 100 datasets."
        : datasets.some((dataset) => !dataset.activeVersion)
          ? "Selected datasets must have published data."
          : uploading
            ? "Wait for the files to finish uploading."
            : upload.files.some((file) => file.status === "error")
              ? "Retry or remove failed attachments."
              : upload.files.some((file) => !file.reviewed)
                ? "Review the attached files."
                : locked
                  ? "Preparing dataset…"
                  : "Send";
  const addFiles = (files: File[]) => {
    if (locked || !files.length) return;
    if (upload.files.length + files.length > 100) {
      setError("Choose up to 100 files.");
      return;
    }
    setError(null);
    guard(() => {
      upload.add(files);
    })();
  };
  const submit = async (objective: string) => {
    if (!objective.trim() || !ready || locked || sending.current) return;
    sending.current = true;
    setError(null);
    try {
      const first = upload.files.length
        ? upload.files[0].file.name.replace(/\.[^.]+$/, "")
        : datasetDisplayName(datasets[0]);
      const dataset =
        attachmentCount > 1 || upload.files.length
          ? await create.mutateAsync({
              brief: objective.trim(),
              capabilityId: null,
              intent: "pending",
              name: attachmentCount > 1 ? `${first} +${attachmentCount - 1}` : first,
              projectId,
              source: {
                ...(upload.files.length && {
                  uploads: upload.files.map((file) => file.uploadId!),
                }),
                ...(datasets.length && { datasets: datasets.map((selected) => selected.id) }),
              },
            })
          : datasets[0];
      setSubmission({
        dataset: dataset.id,
        objective: objective.trim(),
        requestKey: crypto.randomUUID(),
      });
    } catch (err) {
      setError(errorMessage(err, "Couldn't create the dataset."));
      if (!runtime.thread.composer.getState().text) runtime.thread.composer.setText(objective);
    } finally {
      sending.current = false;
    }
  };
  const failure =
    error ||
    (start.error && errorMessage(start.error, "Couldn't start the agent.")) ||
    (source.error && errorMessage(source.error, "Couldn't check the import.")) ||
    (source.data?.state === "error" && "The source import failed. Open the dataset to review it.");

  const runtime = useExternalStoreRuntime<ThreadMessageLike>({
    convertMessage: (message) => message,
    isSendDisabled: sendDisabled,
    messages: [],
    onNew: async (message) =>
      submit(
        message.content
          .filter((part) => part.type === "text")
          .map((part) => part.text)
          .join("\n")
      ),
  });
  useEffect(() => {
    if (failure && submission) runtime.thread.composer.setText(submission.objective);
  }, [failure, submission, runtime]);

  return (
    <AssistantRuntimeProvider runtime={runtime}>
      <UploadReview busy={locked} upload={upload} />
      <WorkshopPrompt
        dragging={dragging}
        formProps={{
          "aria-label": "Prepare data with the Workshop agent",
          onDragLeave: (event) => {
            if (!event.currentTarget.contains(event.relatedTarget as Node | null))
              setDragging(false);
          },
          onDragOver: (event) => {
            event.preventDefault();
            if (!locked) setDragging(true);
          },
          onDrop: (event) => {
            event.preventDefault();
            setDragging(false);
            addFiles(Array.from(event.dataTransfer.files));
          },
          onSubmit: guard(),
        }}
        inputProps={{
          "aria-label": "What would you like to train?",
          disabled: locked,
          id: "workshop-intent",
          onKeyDown: (event) => {
            if (event.key === "Enter") guard()(event);
          },
          onPaste: (event) => {
            if (event.clipboardData.files.length) {
              event.preventDefault();
              addFiles(Array.from(event.clipboardData.files));
            }
          },
          placeholder: "What would you like to train?",
        }}
      >
        {failure && <Alert className="col-span-full mt-2 w-auto">{failure}</Alert>}
        {submission && failure && (
          <div
            aria-live="polite"
            className="col-span-full mt-2 flex items-center gap-2 text-xs text-muted-foreground"
          >
            <span>Request retained</span>
            {start.isError && (
              <Button
                onClick={() => start.variables && start.mutate(start.variables)}
                size="xs"
                type="button"
                variant="secondary"
              >
                Retry
              </Button>
            )}
            {source.isError && (
              <Button
                onClick={() => void source.refetch()}
                size="xs"
                type="button"
                variant="secondary"
              >
                Retry
              </Button>
            )}
            <Button
              className="ml-auto"
              onClick={() => onStarted(submission.dataset)}
              size="xs"
              type="button"
              variant="secondary"
            >
              Open dataset
              <Icon.forward />
            </Button>
          </div>
        )}
        <div className="contents">
          <input
            accept=".csv,.tsv,.json,.jsonl,.ndjson,.parquet,.xlsx,.gz,.pdf,.docx,.md,.txt,.png,.jpg,.jpeg,.webp"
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
          <Tooltip>
            <TooltipTrigger asChild>
              <Button
                aria-label="Attach files"
                className="col-start-1 row-start-1"
                disabled={locked}
                onClick={guard(() => fileInput.current?.click())}
                size="icon-sm"
                type="button"
                variant="outline"
              >
                <Icon.add />
              </Button>
            </TooltipTrigger>
            <TooltipContent>Attach files</TooltipContent>
          </Tooltip>
          <ul
            aria-label="Attached data"
            className="workshop-attachments col-span-full row-start-2 mt-2 flex min-w-0 items-center gap-1.5 overflow-x-auto empty:hidden"
            ref={attachments}
          >
            {datasets.map((dataset) => (
              <li
                className="workshop-attachment flex h-7 max-w-44 shrink-0 items-center gap-1 rounded-sm border border-border/70 bg-card pl-1.5 pr-0.5 text-xs text-muted-foreground"
                key={dataset.id}
              >
                <Popover>
                  <PopoverTrigger asChild>
                    <button
                      aria-label={`Dataset details: ${datasetDisplayName(dataset)}`}
                      className="flex min-w-0 items-center gap-1.5 rounded-sm outline-none focus-visible:ring-2 focus-visible:ring-ring/60"
                      type="button"
                    >
                      <Icon.dataset className="size-3.5 shrink-0 text-cat-2" />
                      <span className="truncate">{datasetDisplayName(dataset)}</span>
                    </button>
                  </PopoverTrigger>
                  <PopoverContent align="start" className="w-64 space-y-2 p-3 text-xs" side="top">
                    <p className="break-words font-medium">{datasetDisplayName(dataset)}</p>
                    <p className="text-muted-foreground">
                      {dataset.activeVersion} · {dataset.rows.toLocaleString()} rows
                    </p>
                    <p className="text-muted-foreground">
                      {attachmentCount === 1 ? "Working dataset" : "Source"}
                    </p>
                  </PopoverContent>
                </Popover>
                <Button
                  aria-label={`Remove ${datasetDisplayName(dataset)} from chat`}
                  className="workshop-attachment-remove text-muted-foreground transition-opacity"
                  disabled={locked}
                  onClick={() => onRemoveDataset?.(dataset.id)}
                  size="icon-xs"
                  type="button"
                  variant="ghost"
                >
                  <Icon.close />
                </Button>
              </li>
            ))}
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
          </ul>
          <Tooltip>
            <TooltipTrigger asChild>
              <span
                aria-label="Send"
                className="col-start-3 row-start-1 inline-flex shrink-0 rounded-sm outline-none focus-visible:ring-2 focus-visible:ring-ring/60"
                role="group"
                tabIndex={sendDisabled ? 0 : undefined}
              >
                <ComposerPrimitive.Send asChild>
                  <Button
                    aria-label="Send"
                    disabled={sendDisabled}
                    onClick={guard()}
                    size="icon-sm"
                    type="button"
                    variant="send"
                  >
                    {locked || uploading ? <Spinner size="sm" /> : <Icon.send />}
                  </Button>
                </ComposerPrimitive.Send>
              </span>
            </TooltipTrigger>
            <TooltipContent>{sendHint}</TooltipContent>
          </Tooltip>
        </div>
      </WorkshopPrompt>
    </AssistantRuntimeProvider>
  );
}
