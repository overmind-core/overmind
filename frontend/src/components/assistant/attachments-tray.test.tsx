// @vitest-environment jsdom
// covers: console-logic
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { TooltipProvider } from "@/components/ui/tooltip";
import type { DatasetUpload } from "@/hooks/use-uploads";
import { AttachmentsTray } from "./attachments-tray";

afterEach(cleanup);

it("keeps failed files retryable and reports only measured upload progress", () => {
  const failed: DatasetUpload = {
    error: "Connection lost",
    file: new File(["text"], "notes.txt", { type: "text/plain" }),
    id: "failed",
    percent: 12,
    status: "error",
  };
  const uploading: DatasetUpload = {
    file: new File(["a,b\n1,2"], "rows.csv", { type: "text/csv" }),
    id: "uploading",
    percent: 37,
    status: "uploading",
  };
  const retry = vi.fn(),
    remove = vi.fn();
  const ui = (locked: boolean, status = uploading.status) => (
    <TooltipProvider>
      <AttachmentsTray
        datasets={[]}
        files={[failed, { ...uploading, status }]}
        locked={locked}
        onRemoveDataset={vi.fn()}
        onRemoveFile={remove}
        onRetryFile={retry}
      />
    </TooltipProvider>
  );
  const view = render(ui(false));
  expect(screen.getByRole("progressbar").getAttribute("aria-valuenow")).toBe("37");
  fireEvent.click(screen.getByRole("button", { name: "Retry notes.txt" }));
  expect(retry).toHaveBeenCalledWith(failed);
  fireEvent.click(screen.getByRole("button", { name: "Remove rows.csv" }));
  expect(remove).toHaveBeenCalledWith("uploading");
  view.rerender(ui(true, "counting"));
  expect(screen.getByRole("progressbar").hasAttribute("aria-valuenow")).toBe(false);
  fireEvent.click(screen.getByRole("button", { name: "Retry notes.txt" }));
  fireEvent.click(screen.getByRole("button", { name: "Remove rows.csv" }));
  expect(retry).toHaveBeenCalledTimes(1);
  expect(remove).toHaveBeenCalledTimes(1);
});
