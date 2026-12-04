// @vitest-environment jsdom
// covers: console-logic
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  createMemoryHistory,
  createRootRoute,
  createRoute,
  createRouter,
  RouterProvider,
} from "@tanstack/react-router";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { TooltipProvider } from "@/components/ui/tooltip";
import { Route } from "@/routes/_auth/experiments.$experimentId";
import type { ExperimentRecord } from "./document";

const network = vi.hoisted(() => ({
  plan: vi.fn(),
  read: vi.fn(),
  save: vi.fn(),
  start: vi.fn(),
  stop: vi.fn(),
}));
vi.mock("@/client", () => ({
  default: {
    researchExperiments: {
      researchExperimentsEventsRetrieveRaw: async () => {
        throw new Error("Stream disconnected");
      },
      researchExperimentsPlanCreate: network.plan,
      researchExperimentsRetrieve: network.read,
      researchExperimentsReviseCreate: network.save,
      researchExperimentsRunCreate: network.start,
      researchExperimentsStopCreate: network.stop,
    },
  },
}));
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

it("preserves inspector edits and reviews the acknowledged revision from the canvas", async () => {
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe() {}
      unobserve() {}
      disconnect() {}
    }
  );
  const record: ExperimentRecord = {
    document: {
      edges: [],
      nodes: [
        {
          config: { ports: { inputs: {}, outputs: { report: "artifact" } } },
          id: "analysis",
          kind: "component",
          notes: "",
          operation: null,
          position: { x: 0, y: 0 },
          title: "Analysis",
        },
      ],
    },
    id: "experiment",
    name: "Saved flow",
    node_identities: {},
    objective: "Inspect",
    revisions: [],
    runs: [],
    version: 1,
  };
  network.read.mockResolvedValue({ messages: [], project: "project", record });
  let finish!: () => void;
  network.save.mockImplementation(
    ({ experimentRevisionInputRequest: input }) =>
      new Promise((resolve) => {
        finish = () =>
          resolve({
            messages: [],
            project: "project",
            record: { ...record, document: input.document, version: 2 },
            version: 2,
          });
      })
  );
  const root = createRootRoute();
  const auth = createRoute({ getParentRoute: () => root, id: "_auth" });
  const route = Route.update({
    getParentRoute: () => auth,
    id: "/experiments/$experimentId",
    path: "/experiments/$experimentId",
  } as never);
  const router = createRouter({
    history: createMemoryHistory({
      initialEntries: ["/experiments/experiment?projectId=project&focus=analysis"],
    }),
    routeTree: root.addChildren([auth.addChildren([route])]),
  });
  const client = new QueryClient({
    defaultOptions: { mutations: { retry: false }, queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <TooltipProvider>
        <RouterProvider router={router} />
      </TooltipProvider>
    </QueryClientProvider>
  );
  const title = await screen.findByLabelText("Step name", {}, { timeout: 10000 });
  await act(async () => {
    fireEvent.change(title, { target: { value: "Revised analysis" } });
  });
  await screen.findByText("Unsaved changes");
  fireEvent.click(screen.getByRole("button", { name: "Save" }));
  await waitFor(() => expect(network.save).toHaveBeenCalledTimes(1));
  expect((screen.getByLabelText("Step name") as HTMLInputElement).readOnly).toBe(true);
  await act(async () => finish());
  await screen.findByText("Saved");
  expect((screen.getByLabelText("Step name") as HTMLInputElement).value).toBe("Revised analysis");
  network.plan.mockResolvedValue({
    costUsd: null,
    entries: [],
    fingerprint: "saved-revision",
    inputs: [],
    nodeAttempts: 0,
    parameters: {},
    resources: {},
    revision: 2,
  });
  await act(async () => {
    await router.navigate({
      params: { experimentId: "experiment" },
      search: { projectId: "project" },
      to: "/experiments/$experimentId",
    });
  });
  fireEvent.click(await screen.findByRole("button", { name: "Run" }));
  fireEvent.click(screen.getByRole("button", { name: "Review run" }));
  await screen.findByRole("region", { name: "Run review" });
  expect(network.save).toHaveBeenCalledTimes(1);
  expect(network.plan).toHaveBeenCalledWith({
    experimentPlanInputRequest: { parameters: {}, revision: 2 },
    id: "experiment",
  });
  network.start.mockImplementation(async ({ experimentRunInputRequest: input }) => {
    const saved = {
      messages: [],
      project: "project",
      record: {
        ...record,
        runs: [
          {
            artifacts: [],
            budget: {},
            completed_at: null,
            created_at: "2026-12-04T09:00:00Z",
            current_revision: 2,
            execution: "flow",
            id: "flow-run",
            nodes: [],
            request_key: `flow:experiment:${input.requestKey}`,
            result: {},
            revision: 2,
            state: "running",
          },
        ],
        version: 2,
      },
    };
    network.read.mockResolvedValue(saved);
    return saved;
  });
  network.stop.mockImplementation(async () => network.read());
  fireEvent.click(screen.getByRole("button", { name: "Start reviewed run" }));
  fireEvent.click(await screen.findByRole("button", { name: "Stop run" }));
  await waitFor(() =>
    expect(network.stop).toHaveBeenCalledWith({
      experimentStopInputRequest: { run: "flow-run" },
      id: "experiment",
    })
  );
  await act(async () => client.clear());
}, 20000);
