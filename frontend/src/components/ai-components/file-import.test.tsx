// @vitest-environment jsdom
// covers: measured-facts
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import type { DatasetUpload } from "@/hooks/use-uploads";
import { FileImport } from "./file-import";

afterEach(cleanup);
it("shows inspected data and waits for reading before continuing", () => {
  const entry: DatasetUpload = {
    file: new File(["name,score\nexample,2"], "sample.csv"),
    id: "preview",
    percent: 100,
    reviewed: false,
    status: "counting",
    uploadId: "uploaded",
  };
  const onContinue = vi.fn();
  const props = { entry, onContinue, onRead: vi.fn(), onRemove: vi.fn(), onRetry: vi.fn() };
  const view = render(<FileImport {...props} />);
  fireEvent.click(screen.getByRole("button", { name: "Continue" }));
  expect(onContinue).not.toHaveBeenCalled();
  view.rerender(
    <FileImport
      {...props}
      entry={{
        ...entry,
        inspection: {
          bytes: 20,
          columns: ["name", "score"],
          filename: "sample.csv",
          preview: [{ name: "example", score: "2" }],
          rows: 1,
        },
        rows: 1,
        status: "ready",
      }}
    />
  );
  expect(screen.getByRole("cell", { name: "example" })).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: /How the file is read/ }));
  const settings = screen.getByRole("dialog", { name: "File settings" });
  fireEvent.click(within(settings).getByRole("radio", { name: "Semicolon" }));
  expect(props.onRead).toHaveBeenCalledWith({ delimiter: "semicolon" });
  fireEvent.click(within(settings).getByRole("switch", { name: "First row is headers" }));
  expect(props.onRead).toHaveBeenCalledWith({ header: false });
  fireEvent.keyDown(settings, { key: "Escape" });
  fireEvent.click(screen.getByRole("button", { name: "Continue" }));
  expect(onContinue).toHaveBeenCalledTimes(1);
});
