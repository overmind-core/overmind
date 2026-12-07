import { useState } from "react";

import { FileImport } from "@/components/ai-components/file-import";
import { Dialog, DialogBody, DialogContent, DialogTitle } from "@/components/ui/dialog";
import type { useDatasetUploads } from "@/hooks/use-uploads";

export function UploadReview({
  upload,
  busy = false,
}: {
  upload: ReturnType<typeof useDatasetUploads>;
  busy?: boolean;
}) {
  const [dismissed, setDismissed] = useState("");
  const pending = upload.files.filter((file) => !file.reviewed);
  const identity = pending.map((file) => file.id).join(",");
  const selected = upload.files.find((file) => file.id === upload.previewId);
  const entry = selected ?? pending[0];
  if (!entry) return null;
  const close = () => {
    setDismissed(identity);
    upload.setPreviewId(null);
  };
  return (
    <Dialog
      onOpenChange={(open) => {
        setDismissed(open ? "" : identity);
        if (!open) upload.setPreviewId(null);
      }}
      open={!!selected || (pending.length > 0 && dismissed !== identity)}
    >
      <DialogContent
        aria-describedby={undefined}
        className="bg-card sm:w-xl"
        showCloseButton={false}
      >
        <DialogTitle className="sr-only">Import data</DialogTitle>
        <DialogBody className="p-3">
          <FileImport
            busy={busy}
            entry={entry}
            key={entry.id}
            onClose={close}
            onContinue={() => {
              upload.confirm(entry.id);
              upload.setPreviewId(null);
            }}
            onRead={(options) => void upload.inspect(entry, options)}
            onRemove={() => {
              upload.remove(entry.id);
              upload.setPreviewId(null);
            }}
            onRetry={() =>
              entry.uploadId
                ? void upload.inspect(entry, entry.readOptions ?? {})
                : upload.retry(entry)
            }
          />
        </DialogBody>
      </DialogContent>
    </Dialog>
  );
}
