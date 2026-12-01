/** Every dataset query and mutation. Nested JSON blobs (reports, rows, chat)
 *  come back verbatim from the server, so their keys stay snake_case here. */

import { useEffect, useRef, useState } from "react";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import apiClient, { fetchWithAuth } from "@/client";
import { notify } from "@/lib/notify";
import type {
  Cell,
  ColumnStat,
  Dataset,
  DatasetPair,
  DatasetPreparation,
  IntentEnum,
  PaginatedDatasetList,
  PositionEnum,
  SourceRequest,
} from "@/openapi";

export type Intent = IntentEnum;
export type CellState = "queued" | "running" | "ok" | "failed";

export interface ColumnInfo {
  name: string;
  type: string;
  null_rate?: number;
}

/** A page of the grid: `marks` says which rows are new and which values changed. */
export interface RowsPage {
  rows: Array<Record<string, unknown> & { _index: number }>;
  total: number;
  columns: ColumnInfo[];
  offset: number;
  limit: number;
  marks: Record<string, { added?: boolean; before?: Record<string, unknown> }>;
}

export interface RowFilter {
  field: string;
  op: "contains" | "not_contains" | "equals" | "not_equals" | "empty" | "not_empty";
  value?: string;
}

export interface RowsParams {
  offset: number;
  limit: number;
  sort?: string;
  dir?: "asc" | "desc";
  filters?: RowFilter[];
  search?: string;
  diff?: boolean;
}

export type DatasetEvent =
  /** Sent first on every connection; ``again`` when it replaces a dropped one. */
  | { type: "connected"; again: boolean; updated_at: string | null }
  | { type: "assistant" }
  | { type: "assistant.draft"; added: string; at: number; steps: string[] }
  | { type: "land_started" | "land_progress" | "land_done" | "land_failed"; [k: string]: unknown }
  | { type: "run_started" | "run_done" | "run_failed"; cell_id?: string; error?: string }
  | {
      type: "cell_started" | "cell_done" | "cell_failed";
      cell_id: string;
      version?: string;
      state?: CellState;
      rows?: number;
      error?: string;
      cached?: boolean;
    }
  | { type: "dataset_changed" };

/** The query that produced a traces selection, not the ids it matched. */
export interface TraceSelectionSpec {
  filters?: Record<string, string | undefined>;
  search?: string;
  ordering?: string;
  excludeTraceIds?: string[];
  limit?: number | null;
}

/** Wire form (snake_case) — the server reads it as-is. */
export function traceSelectionBody(selection: TraceSelectionSpec) {
  const filters: Record<string, string> = {};
  for (const [key, value] of Object.entries(selection.filters ?? {})) {
    // The table's span display mode is not a dataset selection predicate.
    if (key !== "all_spans" && value !== undefined && value !== "") filters[key] = value;
  }
  return {
    exclude_trace_ids: selection.excludeTraceIds ?? [],
    filters,
    limit: selection.limit ?? null,
    ordering: selection.ordering ?? "",
    search: selection.search ?? "",
  };
}

// One vocabulary for what a dataset is for: the cell, the table, the dialog and the canvas.
export const INTENT_LABEL: Record<string, string> = {
  eval: "Eval",
  pending: "Not set",
  train: "Train",
};

/** The role a partition gives its member dataset. */
export const SPLIT_LABEL: Record<string, string> = {
  calibration: "Calib",
  development: "Dev",
  final: "Test",
  train: "Train",
};

/** The intent as the Console names it, with the training format when one is set. */
export const TRAIN_FORMAT_LABEL: Record<string, string> = { decision: "Decision", sft: "SFT" };

export const intentLabel = (intent: string, trainFormat?: string | null): string =>
  intent === "train" && trainFormat
    ? `Train · ${TRAIN_FORMAT_LABEL[trainFormat] ?? trainFormat}`
    : (INTENT_LABEL[intent] ?? intent);

export const intentOf = (dataset: Dataset | null | undefined): Intent =>
  (dataset?.intent ?? "pending") as Intent;

export const cellsOf = (dataset: Dataset | null | undefined): Cell[] =>
  Array.isArray(dataset?.cells) ? (dataset.cells as Cell[]) : [];

export const isVisibleDatasetColumn = (column: { name: string }): boolean =>
  column.name !== "source_row" &&
  column.name !== "_overmind_provenance" &&
  column.name !== "_overmind_evidence" &&
  column.name !== "_overmind_document_id";

export const columnsOf = (cell: Cell | null | undefined): ColumnInfo[] =>
  Array.isArray(cell?.columns) ? (cell.columns as ColumnInfo[]).filter(isVisibleDatasetColumn) : [];

export const fitOf = (cell: Cell | null | undefined): { ok: boolean; reason: string } =>
  cell?.fits && typeof cell.fits === "object"
    ? (cell.fits as { ok: boolean; reason: string })
    : { ok: false, reason: "" };

export const activeCellOf = (dataset: Dataset | null | undefined): Cell | null => {
  const ran = cellsOf(dataset).filter((c) => c.state === "ok" && c.fingerprint);
  if (dataset?.active) {
    const chosen = ran.find((c) => c.id === dataset.active);
    if (chosen) return chosen;
  }
  return ran.at(-1) ?? null;
};

/** A count as a table shows it: exact below 10,000, then 48.2K and 1.3M. */
export const compactCount = (value: number): string => {
  if (value < 10_000) return value.toLocaleString();
  const [scaled, suffix] = value < 1_000_000 ? [value / 1_000, "K"] : [value / 1_000_000, "M"];
  return `${Number(scaled.toFixed(1)).toLocaleString()}${suffix}`;
};

/** The work a dataset is doing, with its measured counter: "Transforming · 12 of 500 batches". */
export const workText = (
  work: NonNullable<Dataset["work"]>,
  { compact = false }: { compact?: boolean } = {}
): string => {
  const { completed, label, total, unit } = work;
  if (typeof completed !== "number" || unit === "bytes") return label;
  const number = compact ? compactCount : (value: number) => value.toLocaleString();
  const count =
    typeof total === "number" ? `${number(completed)} of ${number(total)}` : number(completed);
  return `${label} · ${count}${unit ? ` ${unit}` : ""}`;
};

export const isBusy = (ds: Dataset | null | undefined): boolean =>
  !!ds &&
  (["queued", "running"].includes(ds.work?.status ?? "") ||
    ds.state === "running" ||
    ds.state === "landing");

/** The used-version block consumers carry (`cell_info`). */
export interface UsedVersionInfo {
  id: string;
  version: string;
  title: string;
  rows: number;
  datasetId: string;
}

export const usedVersionOf = (raw: unknown): UsedVersionInfo | null => {
  if (!raw || typeof raw !== "object" || !("id" in raw)) return null;
  const r = raw as Record<string, unknown>;
  return {
    datasetId: String(r.dataset_id ?? ""),
    id: String(r.id),
    rows: Number(r.rows ?? 0),
    title: String(r.title ?? ""),
    version: String(r.version ?? ""),
  };
};

export const datasetDisplayName = (ds: { name?: string | null; id: string }): string =>
  ds.name?.trim() || `Dataset ${ds.id.slice(0, 8)}`;

const datasetKeys = {
  all: ["datasets"] as const,
  columns: (id: string, cell: string | undefined) => ["datasets", id, "columns", cell] as const,
  detail: (id: string) => ["datasets", "detail", id] as const,
  list: (projectId: string | undefined, filters: DatasetListFilters) =>
    ["datasets", "list", projectId, filters] as const,
  rows: (id: string, cell: string | undefined, params: RowsParams) =>
    ["datasets", id, "rows", cell, params] as const,
  usage: (id: string, cell: string) => ["datasets", id, "usage", cell] as const,
};

export function invalidateDataset(qc: ReturnType<typeof useQueryClient>, id?: string) {
  if (id)
    void qc.invalidateQueries({
      // Published cell rows and column statistics are immutable; unpinned queries follow active.
      predicate: ({ queryKey }) =>
        !["rows", "columns"].includes(String(queryKey[2])) || queryKey[3] === undefined,
      queryKey: ["datasets", id],
    });
  if (id) void qc.invalidateQueries({ queryKey: datasetKeys.detail(id) });
  void qc.invalidateQueries({ queryKey: ["datasets", "list"] });
  void qc.invalidateQueries({ queryKey: ["capability-detail"] });
}

export interface DatasetListFilters {
  capability?: string;
  intent?: string;
  search?: string;
  ordering?: string;
  page?: number;
  pageSize?: number;
}

export function useDatasetPreparationQuery(datasetId: string, cell?: string, revision?: number) {
  const qc = useQueryClient();
  useEffect(() => {
    if (revision === undefined) return;
    // Polling recovers missed events without replacing the graph's cache entry.
    void qc.invalidateQueries({
      exact: true,
      queryKey: ["datasets", datasetId, "preparation", cell],
    });
  }, [qc, datasetId, cell, revision]);
  return useQuery<DatasetPreparation>({
    placeholderData: (previous, query) => (query?.queryKey[1] === datasetId ? previous : undefined),
    queryFn: ({ signal }) =>
      apiClient.datasets.datasetsPreparationRetrieve({ cell, id: datasetId }, { signal }),
    queryKey: ["datasets", datasetId, "preparation", cell],
  });
}

export function useDatasetWorkbenchQuery(datasetId: string) {
  return useQuery({
    queryFn: ({ signal }) =>
      apiClient.datasets.datasetsWorkbenchRetrieve({ id: datasetId, limit: 1 }, { signal }),
    // A run's start and end are announced on the dataset's stream.
    queryKey: ["datasets", datasetId, "workbench"],
  });
}

export function useDatasetsQuery(projectId: string | undefined, filters: DatasetListFilters = {}) {
  return useQuery<PaginatedDatasetList>({
    enabled: !!projectId,
    placeholderData: (previous, query) => (query?.queryKey[2] === projectId ? previous : undefined),
    queryFn: () =>
      apiClient.datasets.datasetsList({
        capability: filters.capability || undefined,
        intent: filters.intent || undefined,
        ordering: filters.ordering || undefined,
        page: filters.page,
        pageSize: filters.pageSize ?? 100,
        project: projectId!,
        search: filters.search || undefined,
      }),
    queryKey: datasetKeys.list(projectId, filters),
  });
}

export async function fetchProjectDatasets(projectId: string, signal?: AbortSignal) {
  const datasets = new Map<string, Dataset>();
  for (let page = 1; ; page += 1) {
    const result = await apiClient.datasets.datasetsList(
      { page, pageSize: 100, project: projectId },
      { signal }
    );
    for (const dataset of result.results) datasets.set(dataset.id, dataset);
    if (!result.next) return [...datasets.values()];
  }
}

export function useProjectDatasetsQuery(projectId: string | undefined) {
  return useQuery({
    enabled: !!projectId,
    queryFn: ({ signal }) => fetchProjectDatasets(projectId!, signal),
    queryKey: ["datasets", "list", projectId, "inventory"],
    // Progress counters move while a dataset is busy. An upload or run started elsewhere
    // records no activity until it ends, so an idle list still looks again.
    refetchInterval: (query) => (query.state.data?.some(isBusy) ? 3000 : 15000),
  });
}

/** One cache entry for a dataset's detail, whichever component reads it. */
export const datasetDetailQuery = (id: string) => ({
  queryFn: () => apiClient.datasets.datasetsRetrieve({ id }),
  queryKey: datasetKeys.detail(id),
});

/** Polls while the dataset is busy; the SSE stream fills the gaps. */
export function useDatasetQuery(id: string | undefined) {
  return useQuery<Dataset>({
    ...datasetDetailQuery(id ?? ""),
    enabled: !!id,
    refetchInterval: (query) => (isBusy(query.state.data) ? 3000 : false),
  });
}

/** Raw fetch: rows carry user column names as keys, which the generated client
 *  would camelize. */
export function useRowsQuery(
  id: string | undefined,
  cell: string | undefined,
  params: RowsParams,
  enabled = true
) {
  return useQuery<RowsPage>({
    enabled: !!id && enabled,
    placeholderData: (previous, query) =>
      query?.queryKey[1] === id && query?.queryKey[3] === cell ? previous : undefined,
    queryFn: async () => {
      const search = new URLSearchParams({
        limit: String(params.limit),
        offset: String(params.offset),
      });
      if (cell) search.set("cell", cell);
      if (params.sort) search.set("sort", params.sort);
      if (params.dir) search.set("dir", params.dir);
      if (params.filters?.length) search.set("filters", JSON.stringify(params.filters));
      if (params.search) search.set("search", params.search);
      if (params.diff) search.set("diff", "1");
      const res = await fetchWithAuth(`/api/datasets/${id}/rows/?${search}`);
      if (!res.ok) {
        const detail = (await res.json().catch(() => null))?.detail;
        throw new Error(typeof detail === "string" ? detail : `Rows failed (HTTP ${res.status}).`);
      }
      return (await res.json()) as RowsPage;
    },
    queryKey: datasetKeys.rows(id ?? "", cell, params),
    retry: false,
  });
}

export function useColumnsQuery(id: string | undefined, cell: string | undefined, enabled = true) {
  return useQuery<ColumnStat[]>({
    enabled: !!id && enabled,
    queryFn: () => apiClient.datasets.datasetsColumnsList({ cell, id: id! }),
    queryKey: datasetKeys.columns(id ?? "", cell),
    retry: false,
  });
}

export interface CreateDatasetInput {
  projectId: string;
  name: string;
  brief?: string;
  intent?: Intent;
  capabilityId?: string | null;
  source?: SourceRequest;
  /** Queue the assistant's first pass, which starts once the source lands. */
  prepare?: boolean;
}

export function useCreateDatasetMutation() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (input: CreateDatasetInput) =>
      apiClient.datasets.datasetsCreate({
        datasetCreateRequest: {
          brief: input.brief,
          capability: input.capabilityId,
          intent: input.intent,
          name: input.name,
          prepare: input.prepare,
          project: input.projectId,
          source: input.source,
        },
      }),
    onSuccess: () => invalidateDataset(qc),
  });
}

export type SplitPosition = PositionEnum;

export interface CreateDatasetSplitInput {
  projectId: string;
  name: string;
  brief?: string;
  capabilityId?: string | null;
  source: SourceRequest;
  evalPercent: number;
  position: SplitPosition;
  groupBy?: string[];
  stratifyBy?: string;
  deduplicate?: boolean;
  prepare?: boolean;
}

/** One source landed as `<name> train` and `<name> eval`. */
export function useCreateDatasetSplitMutation() {
  const qc = useQueryClient();
  return useMutation<DatasetPair, Error, CreateDatasetSplitInput>({
    mutationFn: (input) =>
      apiClient.datasets.datasetsSplitCreate({
        datasetSplitCreateRequest: {
          brief: input.brief,
          capability: input.capabilityId,
          deduplicate: input.deduplicate,
          evalPercent: input.evalPercent,
          groupBy: input.groupBy,
          name: input.name,
          position: input.position,
          prepare: input.prepare,
          project: input.projectId,
          source: input.source,
          stratifyBy: input.stratifyBy,
        },
      }),
    onSuccess: () => invalidateDataset(qc),
  });
}

export function useAttachDatasetSourceMutation(id: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (sourceRequest: SourceRequest) =>
      apiClient.datasets.datasetsSourceCreate({ id, sourceRequest }),
    onError: (err) => notify.error(err, "Couldn't attach the source"),
    onSuccess: () => invalidateDataset(qc, id),
  });
}

export interface DatasetPatch {
  name?: string;
  capability?: string | null;
  intent?: Intent;
  trainFormat?: "sft" | "decision" | "";
  active?: string | null;
}

/** `id` here, or per call for a caller that patches several datasets. */
export function usePatchDatasetMutation(id?: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ id: target = id, ...patch }: DatasetPatch & { id?: string }) =>
      apiClient.datasets.datasetsPartialUpdate({ id: target!, patchedDatasetRequest: patch }),
    onError: (e) => notify.error(e, "Couldn't update dataset"),
    onSuccess: (dataset) => invalidateDataset(qc, dataset.id),
  });
}

export function useDeleteDatasetMutation() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => apiClient.datasets.datasetsDestroy({ id }),
    onError: (e) => notify.error(e, "Couldn't delete dataset"),
    onSuccess: () => invalidateDataset(qc),
  });
}

export async function downloadExport(
  id: string,
  cell: string | undefined,
  fmt: "jsonl" | "csv",
  filename: string
) {
  const params = new URLSearchParams({ fmt });
  if (cell) params.set("cell", cell);
  const res = await fetchWithAuth(`/api/datasets/${id}/export/?${params}`);
  if (!res.ok) {
    const detail = (await res.json().catch(() => null))?.detail;
    throw new Error(typeof detail === "string" ? detail : `Export failed (HTTP ${res.status}).`);
  }
  const blob = await res.blob();
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = `${filename}.${fmt}`;
  a.click();
  URL.revokeObjectURL(url);
}

/** The dataset's one event stream, fetch-based (EventSource cannot send an Authorization
 *  header). An event names what changed; the page reads it again. A hidden tab holds no
 *  connection, and the next one says it replaces a dropped one. */
export function useDatasetEvents(
  datasetId: string | undefined,
  onEvent: (event: DatasetEvent) => void
) {
  const onEventRef = useRef(onEvent);
  useEffect(() => {
    onEventRef.current = onEvent;
  });
  const [visible, setVisible] = useState(() => document.visibilityState === "visible");
  useEffect(() => {
    const update = () => setVisible(document.visibilityState === "visible");
    document.addEventListener("visibilitychange", update);
    return () => document.removeEventListener("visibilitychange", update);
  }, []);
  const connections = useRef(0);

  useEffect(() => {
    if (!datasetId || !visible) return;
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let controller: AbortController | null = null;

    const consume = (line: string) => {
      if (!line.startsWith("data: ")) return;
      try {
        const event = JSON.parse(line.slice(6)) as DatasetEvent;
        if (event.type === "connected") {
          connections.current += 1;
          onEventRef.current({ ...event, again: connections.current > 1 });
        } else onEventRef.current(event);
      } catch {
        // A malformed frame carries nothing worth surfacing.
      }
    };

    const connect = async () => {
      if (cancelled) return;
      controller = new AbortController();
      let buffer = "";
      try {
        const res = await fetchWithAuth(`/api/datasets/${datasetId}/events/`, {
          signal: controller.signal,
        });
        if (!res.ok || !res.body) throw new Error(`events ${res.status}`);
        const reader = res.body.getReader();
        const decoder = new TextDecoder();
        while (true) {
          const { done, value } = await reader.read();
          if (done) break;
          buffer += decoder.decode(value, { stream: true });
          const lines = buffer.split("\n");
          buffer = lines.pop() ?? "";
          for (const line of lines) consume(line.trimEnd());
        }
      } catch {
        // Aborted or dropped — reconnect below.
      }
      if (!cancelled) timer = setTimeout(connect, 3_000);
    };

    void connect();
    return () => {
      cancelled = true;
      controller?.abort();
      if (timer) clearTimeout(timer);
    };
  }, [datasetId, visible]);
}

export const useCancelDatasetMutation = (id: string) => {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: () => apiClient.datasets.datasetsCancelCreate({ id }),
    onError: (error) => notify.error(error, "Cancellation request failed"),
    onSuccess: () => invalidateDataset(qc, id),
  });
};

export const useResumeDatasetImportMutation = (id: string) => {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: () => apiClient.datasets.datasetsResumeImportCreate({ id }),
    onError: (error) => notify.error(error, "Import recovery failed"),
    onSuccess: () => invalidateDataset(qc, id),
  });
};
