// @vitest-environment jsdom
// covers: console-logic
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { TooltipProvider } from "@/components/ui/tooltip";
import { sourceGroups } from "@/lib/entity-mentions";
import type { Dataset } from "@/openapi";
import { AssistantComposer } from "./assistant-composer";

const api = vi.hoisted(() => ({ create: vi.fn(), inspect: vi.fn() }));
vi.mock("@/client", () => ({
  default: {
    datasets: {
      datasetsCreate: api.create,
      datasetsList: () => Promise.resolve({ results: [] }),
      datasetsRetrieve: ({ id }: { id: string }) =>
        Promise.resolve({
          active: "development",
          cells: [
            { fingerprint: "saved", id: `version-${id}`, position: 0, state: "ok" },
            { fingerprint: "subset", id: "development", position: 1, state: "ok" },
          ],
          id,
          state: "ready",
        }),
    },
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
function setupBrowser() {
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
}
it.each([
  "picker",
  "drop",
  "paste",
])("reviews %s attachments before Home can create data", async (method) => {
  setupBrowser();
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

it.each([
  "Datasets",
  "Benchmarks",
])("sends the selected %s link after closing its preview without moving the caret on selection", async (kind) => {
  const href = (id: string) =>
    kind === "Datasets"
      ? `/datasets/${id}?projectId=project`
      : `/evaluations?projectId=project&evalSet=${id}`;
  setupBrowser();
  const client = new QueryClient();
  for (const group of sourceGroups)
    client.setQueryData(
      ["mention-entities", "project", group, ""],
      group === kind
        ? ["one", "two"].map((id) => ({
            group,
            href: href(id),
            id,
            label: "Forecast",
          }))
        : []
    );
  for (const group of ["Agents", "Capabilities", "Integrations", "Deployed models"]) {
    client.setQueryData(
      ["mention-entities", "project", group, ""],
      [{ group, href: `/source/${group}`, id: group, label: "Forecast" }]
    );
  }
  client.setQueryData(["slack-integration", "project"], { connected: false });
  client.setQueryData(["mcp-connections", "project"], { connections: [] });
  const sendMessage = vi.fn().mockResolvedValue("sent");
  render(
    <QueryClientProvider client={client}>
      <TooltipProvider>
        <AssistantComposer
          datasets={[]}
          inventory={
            kind === "Datasets"
              ? ["one", "two"].map((id) => ({ id, name: "Forecast" }) as Dataset)
              : []
          }
          onAddDataset={vi.fn()}
          onRemoveDataset={vi.fn()}
          onStarted={vi.fn()}
          projectId="project"
          sendMessage={sendMessage}
        />
      </TooltipProvider>
    </QueryClientProvider>
  );
  const input = screen.getByRole("combobox") as HTMLTextAreaElement;
  input.focus();
  fireEvent.change(input, {
    target: { selectionEnd: 12, selectionStart: 12, value: "Use Forecast now" },
  });
  expect(screen.getByText("2 matches")).toBeDefined();
  fireEvent.keyDown(input, { key: "ArrowDown" });
  fireEvent.keyDown(input, { key: "Enter" });
  expect(screen.getByRole("link", { name: "Forecast" }).getAttribute("href")).toBe(href("two"));
  expect(document.activeElement).toBe(input);
  expect(input.selectionStart).toBe(12);
  expect(input.value).toBe("Use Forecast now");
  expect(sendMessage).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "Close preview for Forecast" }));
  expect(screen.queryByRole("region", { name: "Source preview" })).toBeNull();
  expect(screen.getByText("Forecast").getAttribute("data-slot")).toBe("chat-inline-citation");
  fireEvent.keyDown(input, { key: "Enter" });
  await waitFor(() =>
    expect(sendMessage).toHaveBeenCalledWith(
      `Use [Forecast](${href("two")}${kind === "Datasets" ? "&cell=version-two" : ""}) now`,
      []
    )
  );
  client.clear();
});
