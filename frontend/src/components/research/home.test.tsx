// @vitest-environment jsdom
// covers: console-logic
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { AssistantComposer } from "@/components/assistant/assistant-composer";
import { TooltipProvider } from "@/components/ui/tooltip";
import { DatasetFromJSON } from "@/openapi";

const api = vi.hoisted(() => ({
  create: vi.fn(),
  dataset: vi.fn(),
  list: vi.fn(),
  navigate: vi.fn(),
  run: vi.fn(),
  sources: vi.fn(),
}));
vi.mock("@/client", () => ({
  default: {
    datasets: { datasetsRetrieve: api.dataset },
    researchExperiments: {
      researchExperimentsCreate: api.create,
      researchExperimentsList: api.list,
      researchExperimentsRunCreate: api.run,
      researchExperimentsSourcesList: api.sources,
    },
  },
}));
vi.mock("@tanstack/react-router", async (original) => ({
  ...(await original<typeof import("@tanstack/react-router")>()),
  createFileRoute: () => () => ({ useNavigate: () => api.navigate }),
}));
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});
const stubLayout = () => {
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe() {}
      unobserve() {}
      disconnect() {}
    }
  );
  vi.stubGlobal("matchMedia", () => ({
    addEventListener() {},
    matches: false,
    removeEventListener() {},
  }));
};
it("sending an experiment request starts the agent with the selected data and opens its workspace", async () => {
  stubLayout();
  const dataset = DatasetFromJSON({
    active: "cell",
    cells: [{ fingerprint: "pinned", id: "cell", state: "ok" }],
    id: "dataset",
    name: "Existing cases",
    roles: ["source"],
    rows: 10,
    state: "idle",
  });
  api.dataset.mockResolvedValue(dataset);
  api.sources.mockResolvedValue([
    { available: true, id: "cell", name: "Existing cases", title: "Source", version: 1 },
  ]);
  api.create.mockResolvedValue({ id: "experiment", runs: 1, state: "running", version: 1 });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <TooltipProvider>
        <AssistantComposer
          datasets={[dataset]}
          onAddDataset={() => {}}
          onRemoveDataset={() => {}}
          onStarted={api.navigate}
          projectId="project"
        />
      </TooltipProvider>
    </QueryClientProvider>
  );
  fireEvent.change(screen.getByRole("combobox", { name: "What do you want to work on?" }), {
    target: { value: "Compare the existing cases" },
  });
  fireEvent.click(screen.getByRole("button", { name: "Send" }));
  await waitFor(() => expect(api.navigate).toHaveBeenCalled());
  expect(api.create).toHaveBeenCalledTimes(1);
  expect(screen.queryByRole("spinbutton", { name: "Run budget in USD" })).toBeNull();
  expect(api.create.mock.calls[0][0].experimentCreateRequest.cells).toEqual(["cell"]);
  client.clear();
});

it("starts an experiment from a message without an attachment", async () => {
  stubLayout();
  api.navigate.mockClear();
  api.dataset.mockClear();
  api.create.mockResolvedValue({ id: "empty-experiment", runs: 1, state: "running", version: 1 });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <TooltipProvider>
        <AssistantComposer
          datasets={[]}
          onAddDataset={() => {}}
          onRemoveDataset={() => {}}
          onStarted={api.navigate}
          projectId="project"
        />
      </TooltipProvider>
    </QueryClientProvider>
  );
  fireEvent.change(screen.getByRole("combobox", { name: "What do you want to work on?" }), {
    target: { value: "Explore this project" },
  });
  fireEvent.click(screen.getByRole("button", { name: "Send" }));
  await waitFor(() => expect(api.navigate).toHaveBeenCalled());
  expect(api.navigate.mock.calls.at(-1)?.[0]).toBe("empty-experiment");
  expect(api.create.mock.calls.at(-1)?.[0].experimentCreateRequest.cells).toEqual([]);
  expect(api.dataset).not.toHaveBeenCalled();
  client.clear();
});

it("keeps the attachment removable without a reservation notice", () => {
  stubLayout();
  const dataset = DatasetFromJSON({
    active: "cell",
    cells: [{ fingerprint: "pinned", id: "cell", state: "ok" }],
    id: "dataset",
    name: "Held-out cases",
    roles: ["source"],
    rows: 10,
    state: "idle",
  });
  const readable = DatasetFromJSON({ ...dataset, id: "other", name: "Training cases" });
  api.sources.mockResolvedValue([
    { available: false, dataset: "dataset", id: "cell", reason: "Reserved for final evaluation" },
    { available: true, dataset: "other", id: "cell-2", reason: "" },
  ]);
  const remove = vi.fn();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <TooltipProvider>
        <AssistantComposer
          datasets={[dataset, readable]}
          onAddDataset={() => {}}
          onRemoveDataset={remove}
          onStarted={api.navigate}
          projectId="project"
        />
      </TooltipProvider>
    </QueryClientProvider>
  );
  expect(screen.queryByText(/reserved for final evaluation/)).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Remove Held-out cases from chat" }));
  expect(remove).toHaveBeenCalledWith("dataset");
  client.clear();
});

it("blocks a message with more than thirty attached datasets", () => {
  stubLayout();
  api.create.mockClear();
  const datasets = Array.from({ length: 31 }, (_, index) =>
    DatasetFromJSON({
      active: `cell-${index}`,
      cells: [{ fingerprint: "pinned", id: `cell-${index}`, state: "ok" }],
      id: `dataset-${index}`,
      name: `Cases ${index}`,
      roles: ["source"],
      rows: 1,
      state: "idle",
    })
  );
  const client = new QueryClient();
  render(
    <QueryClientProvider client={client}>
      <TooltipProvider>
        <AssistantComposer
          datasets={datasets}
          onAddDataset={() => {}}
          onRemoveDataset={() => {}}
          onStarted={api.navigate}
          projectId="project"
        />
      </TooltipProvider>
    </QueryClientProvider>
  );
  fireEvent.change(screen.getByRole("combobox", { name: "What do you want to work on?" }), {
    target: { value: "Compare these datasets" },
  });
  expect(screen.getByRole("button", { name: "Send" }).hasAttribute("disabled")).toBe(true);
  expect(api.create).not.toHaveBeenCalled();
  client.clear();
});
