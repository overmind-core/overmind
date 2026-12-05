import { useState } from "react";

import { FileImport } from "@/components/ai-components/file-import";
import { Dialog, DialogBody, DialogContent, DialogTitle } from "@/components/ui/dialog";
import type { useDatasetUploads } from "@/hooks/use-uploads";

/** Opens on each file that is not reviewed yet, or on the one a person picked to look at. */
export function UploadReview({
  upload,
  busy = false,
}: {
  upload: ReturnType<typeof useDatasetUploads>;
  busy?: boolean;
}) {
  // Closing hides the review until another file arrives, not until the page reloads.
  const [dismissed, setDismissed] = useState("");
  const pending = upload.files.filter((file) => !file.reviewed);
  const waiting = pending.map((file) => file.id).join(",");
  const picked = upload.files.find((file) => file.id === upload.previewId);
  const entry = picked ?? pending[0];
  if (!entry) return null;
  const close = () => {
    setDismissed(waiting);
    upload.setPreviewId(null);
  };
  return (
    <Dialog
      onOpenChange={(open) => {
        if (!open) close();
      }}
      open={!!picked || (pending.length > 0 && dismissed !== waiting)}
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
              entry.uploadId ? void upload.inspect(entry, entry.options ?? {}) : upload.retry(entry)
            }
          />
        </DialogBody>
      </DialogContent>
    </Dialog>
  );
}
