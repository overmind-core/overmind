// @vitest-environment jsdom
// covers: console-logic
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { TooltipProvider } from "@/components/ui/tooltip";
import { CellFromJSON, DatasetFromJSON } from "@/openapi";
import { ExperimentWorkshopCell } from "./workshop-cell";
import { WorkshopCluster } from "./workshop-cluster";

const network = vi.hoisted(() => ({ dataset: vi.fn(), rows: vi.fn() }));
vi.mock("@/client", () => ({
  default: {
    datasets: { datasetsColumnsList: () => Promise.resolve([]), datasetsRetrieve: network.dataset },
  },
  fetchWithAuth: network.rows,
}));
vi.mock("@tanstack/react-router", () => ({ useNavigate: () => vi.fn() }));
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  vi.unstubAllGlobals();
});

beforeEach(() => {
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe() {}
      disconnect() {}
    }
  );
});

it("uses the Workshop script and paged grid against the exact cell's owning dataset", async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  network.dataset.mockResolvedValue(
    DatasetFromJSON({
      cells: [],
      id: "owner",
      name: "Prepared cases",
      project: "project",
      roles: [],
      source_kind: "pending",
      source_spec: {},
    })
  );
  network.rows.mockImplementation((url: string) => {
    const params = new URL(url, "http://localhost").searchParams;
    const offset = Number(params.get("offset"));
    return Promise.resolve(
      new Response(
        JSON.stringify({
          columns: [{ name: "value", type: "string" }],
          limit: 10,
          marks: {},
          offset,
          rows: [{ _index: offset, value: `case-${offset}` }],
          total: 20,
        })
      )
    );
  });
  const cell = CellFromJSON({
    columns: [{ name: "value", type: "string" }],
    fingerprint: "retained",
    fits: { ok: true },
    frozen: true,
    id: "exact-cell",
    position: 1,
    review: {},
    rows: 20,
    script: "print('retained script')",
    state: "ok",
    title: "Clean cases",
    transformation: { execution: "isolated_container" },
    version: "1.1",
  });
  const view = () => (
    <QueryClientProvider client={client}>
      <TooltipProvider>
        <ExperimentWorkshopCell
          active={false}
          entry={{
            cell,
            dataset: "owner",
            datasetName: "Prepared cases",
            intent: "pending",
            role: "",
            trainFormat: "",
          }}
          onSelect={() => {}}
          selected={false}
          terminal
        />
      </TooltipProvider>
    </QueryClientProvider>
  );
  render(view());
  expect(await screen.findByText("case-0")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: /Script.*Executed by Overmind/ }));
  expect(await screen.findByLabelText("Script of Clean cases")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Go to next page" }));
  expect(await screen.findByText("case-10")).toBeTruthy();
  await waitFor(() =>
    expect(network.rows).toHaveBeenCalledWith(
      expect.stringContaining("/api/datasets/owner/rows/?limit=10&offset=10&cell=exact-cell")
    )
  );
  fireEvent.click(screen.getByRole("button", { name: "Export 1.1 Clean cases" }));
  expect(await screen.findByRole("dialog", { name: "Export 1.1 Clean cases" })).toBeTruthy();
  client.clear();
});

it("stacks real Workshop tables and preserves the front cell pagination when expanded", async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  network.rows.mockImplementation((url: string) => {
    const params = new URL(url, "http://localhost").searchParams;
    const offset = Number(params.get("offset"));
    return Promise.resolve(
      new Response(
        JSON.stringify({
          columns: [{ name: "value", type: "string" }],
          limit: 10,
          marks: {},
          offset,
          rows: [{ _index: offset, value: `${params.get("cell")}-${offset}` }],
          total: 20,
        })
      )
    );
  });
  const preparation = {
    edges: [{ kind: "split" as const, source: "source", target: "train", value: "train" }],
    nodes: ["source", "train"].map((id) => ({
      cell: CellFromJSON({
        columns: [{ name: "value", type: "string" }],
        fingerprint: "retained",
        id,
        position: 0,
        rows: 20,
        state: "ok",
        title: id,
        transformation: {},
        version: "1.0",
      }),
      dataset: id,
      datasetName: "Training cases",
      intent: "train",
      role: id === "train" ? "train" : "",
      trainFormat: "",
    })),
    selected: "source",
  };
  const view = (collapsed: boolean) => (
    <QueryClientProvider client={client}>
      <TooltipProvider>
        <WorkshopCluster cellWidth={960} collapsed={collapsed} preparation={preparation} />
      </TooltipProvider>
    </QueryClientProvider>
  );
  const rendered = render(view(true));
  const front = screen.getByRole("article", { name: "train" });
  expect(await within(front).findByText("train-0")).toBeTruthy();
  expect(screen.queryByRole("article", { name: "source" })).toBeNull();
  fireEvent.click(within(front).getByRole("button", { name: "Go to next page" }));
  expect(await within(front).findByText("train-10")).toBeTruthy();
  rendered.rerender(view(false));
  expect(screen.getByRole("article", { name: "train" })).toBe(front);
  expect(
    await within(screen.getByRole("article", { name: "source" })).findByText("source-0")
  ).toBeTruthy();
  expect(within(front).getByText("train-10")).toBeTruthy();
  rendered.rerender(view(true));
  expect(within(screen.getByRole("article", { name: "train" })).getByText("train-10")).toBeTruthy();
  client.clear();
});
