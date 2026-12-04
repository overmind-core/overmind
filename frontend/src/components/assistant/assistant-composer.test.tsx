// @vitest-environment jsdom
// covers: console-logic
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { TooltipProvider } from "@/components/ui/tooltip";
import { AssistantComposer } from "./assistant-composer";

const api = vi.hoisted(() => ({ create: vi.fn(), inspect: vi.fn() }));
vi.mock("@/client", () => ({
  default: {
    datasets: { datasetsCreate: api.create, datasetsList: () => Promise.resolve({ results: [] }) },
    uploads: {
      uploadsChunkUpdate: ({ body, offset }: { body: Blob; offset: number }) =>
        Promise.resolve({ received: offset + body.size }),
      uploadsCreate: () =>
        Promise.resolve({ chunkBytes: 1024, maxBytes: 4096, uploadId: "upload" }),
      uploadsInspectCreate: api.inspect,
      uploadsRetrieve: () => Promise.resolve({ received: 0 }),
    },
  },
}));
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});
it.each([
  "picker",
  "drop",
  "paste",
])("reviews %s attachments before Home can create data", async (method) => {
  vi.stubGlobal("matchMedia", () => ({
    addEventListener() {},
    matches: true,
    removeEventListener() {},
  }));
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe() {}
      unobserve() {}
      disconnect() {}
    }
  );
  Element.prototype.scrollIntoView = vi.fn();
  api.inspect.mockResolvedValue({ columns: ["name"], preview: [{ name: "Example" }], rows: 1 });
  api.create.mockRejectedValue(new Error("Retained test stop"));
  const client = new QueryClient({
    defaultOptions: { mutations: { retry: false }, queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <TooltipProvider>
        <AssistantComposer
          datasets={[]}
          onAddDataset={vi.fn()}
          onRemoveDataset={vi.fn()}
          onStarted={vi.fn()}
          projectId="project"
        />
      </TooltipProvider>
    </QueryClientProvider>
  );
  const input = screen.getByRole("combobox", { name: "What do you want to work on?" });
  fireEvent.change(input, { target: { value: "Prepare this data" } });
  const files = [new File(["name\nExample"], "data.csv")];
  if (method === "picker")
    fireEvent.change(screen.getByLabelText("Attach dataset files"), { target: { files } });
  if (method === "drop")
    fireEvent.drop(screen.getByRole("form", { name: "Start with the assistant" }), {
      dataTransfer: { files },
    });
  if (method === "paste") fireEvent.paste(input, { clipboardData: { files } });
  await screen.findByRole("cell", { name: "Example" });
  expect(api.inspect.mock.calls[0][0].inspectUploadRequest.preview).toBe(true);
  fireEvent.click(screen.getByRole("button", { name: "Close" }));
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  fireEvent.keyDown(input, { key: "Enter" });
  expect(api.create).not.toHaveBeenCalled();
  expect(screen.queryByRole("button", { name: "Review files" })).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "View data.csv" }));
  fireEvent.click(await screen.findByRole("button", { name: "Continue" }));
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  fireEvent.click(screen.getByRole("button", { name: "View data.csv" }));
  await screen.findByRole("cell", { name: "Example" });
  expect(api.inspect).toHaveBeenCalledTimes(1);
  fireEvent.click(screen.getByRole("button", { name: "Close" }));
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  fireEvent.keyDown(input, { key: "Enter" });
  await waitFor(() => expect(api.create).toHaveBeenCalledTimes(1));
  expect(api.create.mock.calls[0][0].datasetCreateRequest.source).toEqual({ uploads: ["upload"] });
  client.clear();
});
