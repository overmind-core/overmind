import { useCallback, useEffect, useRef, useState } from "react";

import apiClient from "@/client";
import { isPermanentApiRefusal } from "@/lib/api-error";
import { formatBytes } from "@/lib/formatters";
import type {
  UploadInspection,
  UploadReadOptionsRequest,
  UploadReserved,
  UploadState,
} from "@/openapi";

export interface UploadProgress {
  sent: number;
  total: number;
  filename: string;
}

/** The server's refusal reason, when there is one — never a generic code. */
async function uploadError(err: unknown): Promise<Error> {
  return err instanceof Error ? err : new Error("Upload failed.");
}

/** Send a file in chunks, resuming from whatever the server already holds. */
const CHUNK_ATTEMPTS = 4;

/** The server stores a chunk once however often it arrives, so a dropped
 *  connection is answered by sending the same bytes again. A refusal is final. */
async function sendChunk(
  body: Blob,
  id: string,
  offset: number,
  signal?: AbortSignal
): Promise<UploadState> {
  for (let attempt = 1; ; attempt++) {
    try {
      return await apiClient.uploads.uploadsChunkUpdate({ body, id, offset }, { signal });
    } catch (err) {
      const refused = isPermanentApiRefusal(err);
      if (refused || signal?.aborted || attempt === CHUNK_ATTEMPTS) throw await uploadError(err);
      await new Promise((resolve) => setTimeout(resolve, 500 * 2 ** attempt));
    }
  }
}

async function uploadFile(
  file: File,
  onProgress: (p: UploadProgress) => void,
  signal?: AbortSignal
): Promise<string> {
  let reserved: UploadReserved;
  try {
    reserved = await apiClient.uploads.uploadsCreate(
      {
        beginUploadRequest: { filename: file.name },
      },
      { signal }
    );
  } catch (err) {
    throw await uploadError(err);
  }
  if (file.size > reserved.maxBytes) {
    throw new Error(
      `${file.name} is ${formatBytes(file.size)}. The limit for this file type is ${formatBytes(reserved.maxBytes)}.`
    );
  }
  let sent = (await apiClient.uploads.uploadsRetrieve({ id: reserved.uploadId }, { signal }))
    .received;
  onProgress({ filename: file.name, sent, total: file.size });
  while (sent < file.size) {
    if (signal?.aborted) throw new DOMException("Upload cancelled", "AbortError");
    const end = Math.min(sent + reserved.chunkBytes, file.size);
    sent = (await sendChunk(file.slice(sent, end), reserved.uploadId, sent, signal)).received;
    onProgress({ filename: file.name, sent, total: file.size });
  }
  return reserved.uploadId;
}

export interface DatasetUpload {
  id: string;
  file: File;
  status: "queued" | "uploading" | "counting" | "ready" | "error";
  percent: number;
  uploadId?: string;
  rows?: number | null;
  error?: string;
  /** The first rows, their columns and a workbook's sheets, as the options read them. */
  inspection?: UploadInspection;
  options?: UploadReadOptionsRequest;
  /** A person looked at the preview and chose Continue; sending waits for it. */
  reviewed?: boolean;
}

/** A file read as rows, whose first rows and read options a person reviews before it lands. */
export function tabular(name: string) {
  return /\.(csv|tsv|json|jsonl|ndjson|parquet|xlsx)(\.gz)?$/i.test(name);
}

export function useDatasetUploads() {
  const [files, setFiles] = useState<DatasetUpload[]>([]);
  const [previewId, setPreviewId] = useState<string | null>(null);
  const controllers = useRef(new Map<string, AbortController>());
  const queue = useRef(Promise.resolve());

  const reset = useCallback(() => {
    for (const controller of controllers.current.values()) controller.abort();
    controllers.current.clear();
    queue.current = Promise.resolve();
    setFiles([]);
    setPreviewId(null);
  }, []);

  useEffect(() => reset, [reset]);

  const enqueue = useCallback((entry: DatasetUpload) => {
    const controller = new AbortController();
    controllers.current.set(entry.id, controller);
    const update = (patch: Partial<DatasetUpload>) => {
      if (!controller.signal.aborted) {
        setFiles((previous) =>
          previous.map((file) => (file.id === entry.id ? { ...file, ...patch } : file))
        );
      }
    };
    queue.current = queue.current.then(async () => {
      if (controller.signal.aborted) return;
      try {
        update({ status: "uploading" });
        const uploadId = await uploadFile(
          entry.file,
          (progress) => {
            update({ percent: Math.round((progress.sent / Math.max(progress.total, 1)) * 100) });
          },
          controller.signal
        );
        if (controller.signal.aborted) return;
        update({ status: "counting", uploadId });
        const inspection = await inspectUpload(uploadId, entry, controller.signal);
        update({ inspection, rows: inspection.rows, status: "ready", uploadId });
      } catch (err) {
        if (!controller.signal.aborted) {
          const error = await uploadError(err);
          update({ error: error.message, status: "error" });
        }
      } finally {
        if (controllers.current.get(entry.id) === controller) controllers.current.delete(entry.id);
      }
    });
  }, []);

  const add = useCallback(
    (incoming: File[]) => {
      const entries: DatasetUpload[] = incoming.map((file) => ({
        file,
        id: crypto.randomUUID(),
        percent: 0,
        // Documents and images have no rows to preview or read options to choose.
        reviewed: !tabular(file.name),
        status: "queued",
      }));
      setFiles((previous) => [...previous, ...entries]);
      for (const entry of entries) enqueue(entry);
    },
    [enqueue]
  );

  const remove = useCallback((id: string) => {
    controllers.current.get(id)?.abort();
    controllers.current.delete(id);
    setFiles((previous) => previous.filter((file) => file.id !== id));
  }, []);

  const retry = useCallback(
    (entry: DatasetUpload) => {
      const next: DatasetUpload = { ...entry, error: undefined, percent: 0, status: "queued" };
      setFiles((previous) => previous.map((file) => (file.id === entry.id ? next : file)));
      enqueue(next);
    },
    [enqueue]
  );

  /** Read an uploaded file again with other options; it needs a fresh review. */
  const inspect = useCallback(async (entry: DatasetUpload, options: UploadReadOptionsRequest) => {
    const uploadId = entry.uploadId;
    if (!uploadId) return;
    controllers.current.get(entry.id)?.abort();
    const controller = new AbortController();
    controllers.current.set(entry.id, controller);
    const update = (patch: Partial<DatasetUpload>) => {
      if (!controller.signal.aborted)
        setFiles((previous) =>
          previous.map((file) => (file.id === entry.id ? { ...file, ...patch } : file))
        );
    };
    update({ error: undefined, options, reviewed: false, status: "counting" });
    try {
      const inspection = await inspectUpload(uploadId, { ...entry, options }, controller.signal);
      update({ inspection, rows: inspection.rows, status: "ready" });
    } catch (err) {
      if (!controller.signal.aborted)
        update({ error: (await uploadError(err)).message, status: "error" });
    } finally {
      if (controllers.current.get(entry.id) === controller) controllers.current.delete(entry.id);
    }
  }, []);

  const confirm = useCallback(
    (id: string) =>
      setFiles((previous) =>
        previous.map((file) =>
          file.id === id && file.status === "ready" ? { ...file, reviewed: true } : file
        )
      ),
    []
  );

  return { add, confirm, files, inspect, previewId, remove, reset, retry, setPreviewId };
}

function inspectUpload(
  uploadId: string,
  entry: DatasetUpload,
  signal: AbortSignal
): Promise<UploadInspection> {
  return apiClient.uploads.uploadsInspectCreate(
    {
      id: uploadId,
      inspectUploadRequest: { options: entry.options, preview: true, size: entry.file.size },
    },
    { signal }
  );
}
