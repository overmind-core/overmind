import { useState } from "react";

import { AnimatePresence } from "motion/react";

import apiClient from "@/client";
import { Attachment } from "@/components/datasets/attachment";
import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { activeCellOf, datasetDisplayName, useProjectDatasetsQuery } from "@/hooks/use-datasets";
import type { useDatasetUploads } from "@/hooks/use-uploads";
import type { Dataset } from "@/openapi";

export const ATTACH_ACCEPT =
  ".csv,.tsv,.json,.jsonl,.ndjson,.parquet,.xlsx,.gz,.pdf,.docx,.md,.txt,.png,.jpg,.jpeg,.webp";
// An attached file lands before the message goes with it; past this the send fails.
const LANDING_SECONDS = 600;
export const stripExtension = (name: string) => name.replace(/(\.[a-z0-9]+){1,2}$/i, "");

type Uploads = ReturnType<typeof useDatasetUploads>;

/** The "+" menu: attach files, or pick datasets of the project. */
export function AttachMenu({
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

/** The datasets and files attached to the next message. */
export function AttachedData({
  datasets,
  upload,
  locked,
  onRemoveDataset,
}: {
  datasets: Dataset[];
  upload: Uploads;
  locked: boolean;
  onRemoveDataset: (id: string) => void;
}) {
  if (!datasets.length && !upload.files.length) return null;
  return (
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
            onClick={() => onRemoveDataset(dataset.id)}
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
  );
}

/** The dataset version of each attachment once it lands: the picked datasets' active
 *  versions, and every dataset the uploaded files published, one per set of columns or
 *  workbook sheet. ``uploaded`` is the dataset already made from the files, if any. */
export async function attachedCells({
  uploaded,
  datasets,
  signal,
  onLanding,
}: {
  uploaded?: string;
  datasets: Dataset[];
  signal: AbortSignal;
  onLanding: (name: string) => void;
}) {
  const ids = [...new Set([uploaded, ...datasets.map((dataset) => dataset.id)].filter(Boolean))];
  const readyCell = (dataset: Dataset) => {
    const cell = activeCellOf(dataset);
    if (dataset.state === "error" || !cell)
      throw new Error("The attached data has no ready version. Check its import before sending.");
    return { cell: cell.id, name: datasetDisplayName(dataset) };
  };
  const found = await Promise.all(
    ids.map(async (id) => {
      const deadline = Date.now() + LANDING_SECONDS * 1000;
      let dataset = await apiClient.datasets.datasetsRetrieve({ id: id! }, { signal });
      while (dataset.state === "landing") {
        if (Date.now() > deadline)
          throw new Error(
            `${datasetDisplayName(dataset)} is still landing. Send again once it lands.`
          );
        onLanding(datasetDisplayName(dataset));
        await new Promise((resolve) => window.setTimeout(resolve, 1000));
        signal.throwIfAborted();
        dataset = await apiClient.datasets.datasetsRetrieve({ id: id! }, { signal });
      }
      if (id !== uploaded) return [readyCell(dataset)];
      const groups =
        (dataset.sourceSpec as { column_groups?: { dataset: string }[] }).column_groups ?? [];
      const others = await Promise.all(
        groups
          .filter((group) => group.dataset !== id)
          .map(async (group) =>
            readyCell(await apiClient.datasets.datasetsRetrieve({ id: group.dataset }, { signal }))
          )
      );
      return [readyCell(dataset), ...others];
    })
  );
  onLanding("");
  return found.flat();
}
