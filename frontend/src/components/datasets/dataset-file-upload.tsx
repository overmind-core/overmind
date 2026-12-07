import { useRef } from "react";

import {
  FileImport,
  FileImportPicker,
  IMPORT_ACCEPT,
} from "@/components/ai-components/file-import";
import type { useDatasetUploads } from "@/hooks/use-uploads";

export function DatasetFileUpload({
  upload,
  busy = false,
  onError,
}: {
  upload: ReturnType<typeof useDatasetUploads>;
  busy?: boolean;
  onError: (message: string | null) => void;
}) {
  const input = useRef<HTMLInputElement>(null);
  const add = (files: File[]) => {
    if (busy) return;
    if (upload.files.length + files.length > 100) {
      onError("Choose up to 100 files.");
      return;
    }
    onError(null);
    upload.add(files);
  };
  return (
    <div className="flex min-w-0 flex-col gap-3">
      {upload.files.map((entry) => (
        <FileImport
          busy={busy}
          entry={entry}
          key={entry.id}
          onContinue={() => upload.confirm(entry.id)}
          onRead={(options) => void upload.inspect(entry, options)}
          onRemove={() => upload.remove(entry.id)}
          onRetry={() =>
            entry.uploadId
              ? void upload.inspect(entry, entry.readOptions ?? {})
              : upload.retry(entry)
          }
        />
      ))}
      {upload.files.length > 0 && (
        <>
          <input
            accept={IMPORT_ACCEPT}
            aria-label="Choose dataset files"
            className="hidden"
            disabled={busy}
            multiple
            onChange={(event) => {
              add(Array.from(event.target.files ?? []));
              event.target.value = "";
            }}
            ref={input}
            type="file"
          />
          <button
            className="self-start text-xs text-muted-foreground underline underline-offset-2"
            disabled={busy}
            onClick={() => input.current?.click()}
            type="button"
          >
            Add files
          </button>
        </>
      )}
      {upload.files.length === 0 && (
        <FileImportPicker disabled={busy} onError={onError} onFiles={add} />
      )}
    </div>
  );
}
