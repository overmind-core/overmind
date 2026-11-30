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

const network = vi.hoisted(() => ({ read: vi.fn(), save: vi.fn() }));
vi.mock("@/client", () => ({
  default: {
    researchExperiments: {
      researchExperimentsEventsRetrieveRaw: async () => {
        throw new Error("Stream disconnected");
      },
      researchExperimentsRetrieve: network.read,
      researchExperimentsReviseCreate: network.save,
    },
  },
}));
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

it("locks edits while saving from the inspector and preserves the acknowledged document", async () => {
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
  const title = await screen.findByLabelText("Step name");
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
  await act(async () => client.clear());
}, 10000);
