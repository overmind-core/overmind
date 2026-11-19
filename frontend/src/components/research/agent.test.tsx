// @vitest-environment jsdom
// covers: console-logic
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { TooltipProvider } from "@/components/ui/tooltip";
import { ExperimentAgent } from "./agent";
import type { ExperimentRecord } from "./document";

const api = vi.hoisted(() => ({ change: vi.fn(), send: vi.fn(), stop: vi.fn() }));
vi.mock("@/client", () => ({
  default: {
    researchExperiments: {
      researchExperimentsMessagesControlCreate: api.change,
      researchExperimentsMessagesCreate: api.send,
      researchExperimentsStopCreate: api.stop,
    },
  },
}));
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});
const record: ExperimentRecord = {
  document: { edges: [], nodes: [] },
  id: "experiment",
  name: "Compare models",
  node_identities: {},
  objective: "Compare models",
  revisions: [],
  runs: [
    {
      artifacts: [],
      budget: {},
      completed_at: null,
      created_at: "2026-11-16T00:00:00Z",
      current_revision: 1,
      id: "run",
      nodes: [],
      result: {},
      revision: 1,
      state: "running",
    },
  ],
  version: 1,
};
function setup(shownRecord = record) {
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
  Element.prototype.scrollIntoView = vi.fn();
  const client = new QueryClient({
    defaultOptions: { mutations: { retry: false }, queries: { retry: false } },
  });
  const beforeSend = vi.fn().mockResolvedValue(1);
  render(
    <QueryClientProvider client={client}>
      <TooltipProvider>
        <ExperimentAgent
          beforeSend={beforeSend}
          messages={[
            { id: "run:user", role: "user", status: "delivered", text: "Compare models" },
            {
              code: "print(1)",
              id: "run:activity",
              role: "activity",
              status: "running",
              text: "Inspecting the source",
              tool: "python",
            },
            {
              id: "run:queued",
              queuePosition: 0,
              revision: 2,
              role: "user",
              status: "pending",
              text: "Also compare latency",
            },
          ]}
          onSelect={() => {}}
          readOnly={false}
          record={shownRecord}
        />
      </TooltipProvider>
    </QueryClientProvider>
  );
  return { beforeSend, client };
}
it("shows real activity, restores a rejected follow-up, and stops the run", async () => {
  api.send.mockRejectedValue(new Error("Request could not be saved"));
  api.stop.mockResolvedValue({ id: "experiment" });
  const { client, beforeSend } = setup();
  expect(await screen.findByText("Inspecting the source")).toBeTruthy();
  expect(screen.getByLabelText("Experiment phase").textContent).toBe("Drafting");
  expect(screen.getByText("Also compare latency")).toBeTruthy();
  fireEvent.change(screen.getByRole("textbox", { name: "Research follow-up" }), {
    target: { value: "Compare accuracy too" },
  });
  fireEvent.click(screen.getByRole("button", { name: "Queue" }));
  await waitFor(() => expect(api.send).toHaveBeenCalledTimes(1));
  expect(beforeSend).toHaveBeenCalledTimes(1);
  await waitFor(() =>
    expect(
      (screen.getByRole("textbox", { name: "Research follow-up" }) as HTMLTextAreaElement).value
    ).toBe("Compare accuracy too")
  );
  expect(screen.getByText("Request could not be saved")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Stop" }));
  await waitFor(() =>
    expect(api.stop).toHaveBeenCalledWith({
      experimentStopInputRequest: { run: "run" },
      id: "experiment",
    })
  );
  fireEvent.click(screen.getByRole("button", { name: "Close full conversation" }));
  expect(screen.queryByText("Compare models")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Open full conversation" }));
  expect(screen.getByText("Compare models")).toBeTruthy();
  client.clear();
});

it("keeps the controller chat and stop action when its newer child flow is executing", async () => {
  api.stop.mockResolvedValue({ id: "experiment" });
  const { client } = setup({
    ...record,
    runs: [
      { ...record.runs[0], controller: "run", execution: "flow", id: "child", phase: "executing" },
      { ...record.runs[0], flow_run: "child", phase: "executing" },
    ],
  });
  expect(screen.getByLabelText("Experiment phase").textContent).toBe("Executing");
  expect(screen.getByText("Also compare latency")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Stop" }));
  await waitFor(() =>
    expect(api.stop).toHaveBeenCalledWith({
      experimentStopInputRequest: { run: "run" },
      id: "experiment",
    })
  );
  client.clear();
});
it("edits a queued message using its persisted revision", async () => {
  api.change.mockResolvedValue({ id: "experiment" });
  const { client } = setup();
  fireEvent.click(screen.getByRole("button", { name: "Edit queued message 1" }));
  fireEvent.change(screen.getByRole("textbox", { name: "Edit queued message" }), {
    target: { value: "Compare p95 latency" },
  });
  fireEvent.click(screen.getByRole("button", { name: "Save" }));
  await waitFor(() =>
    expect(api.change).toHaveBeenCalledWith({
      id: "experiment",
      workshopMessageControlRequest: {
        command: "edit",
        message: "queued",
        requestKey: expect.any(String),
        revision: 2,
        text: "Compare p95 latency",
      },
    })
  );
  client.clear();
});
