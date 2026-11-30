// @vitest-environment jsdom
// covers: console-logic
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import type { NodeReceipt } from "./document";
import { TrainingEvidence } from "./training-evidence";

const network = vi.hoisted(() => ({ events: vi.fn(), executions: vi.fn(), job: vi.fn() }));
vi.mock("@/client", () => ({
  default: {
    finetuningJobs: {
      finetuningJobsLossCurvesRetrieve: async () => ({
        epochs: [],
        train_loss: [],
        valid_loss: [],
      }),
      finetuningJobsRetrieve: network.job,
    },
    trainingCampaigns: { trainingCampaignsRetrieve: async () => ({ record: { trials: [] } }) },
    trainingExecutions: {
      trainingExecutionsEventsList: network.events,
      trainingExecutionsList: network.executions,
    },
  },
}));
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  vi.unstubAllGlobals();
});

const attempt: NodeReceipt = {
  action: "action",
  arguments: {},
  completed_at: null,
  current: true,
  identity: "identity",
  node: "train",
  outputs: { model: { campaign: "campaign", job: "job", kind: "model" } },
  result: null,
  revision: 1,
  started_at: null,
  state: "running",
  tool: "train",
};
const execution = (id: string, generation: number) => ({
  generation,
  id,
  program: { files: {}, fingerprint: id, manifest: {} },
  state: "succeeded",
});

it("discovers a later execution after an empty list and keeps job metrics outside the selected generation", async () => {
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe() {}
      unobserve() {}
      disconnect() {}
    }
  );
  network.job.mockResolvedValue({ status: "running" });
  network.executions
    .mockResolvedValueOnce([])
    .mockResolvedValue([execution("first", 1), execution("second", 2)]);
  network.events.mockImplementation(async ({ id }) => [
    { kind: "metric", observedAt: new Date(), payload: id, sequence: 1 },
  ]);
  const client = new QueryClient({ defaultOptions: { queries: { gcTime: 0, retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <TrainingEvidence attempts={[attempt]} view="output" />
    </QueryClientProvider>
  );
  await screen.findByText("No retained training execution is available for this job.");
  await waitFor(() => expect(screen.getByLabelText("Training generation")).toBeTruthy(), {
    timeout: 6500,
  });
  fireEvent.change(screen.getByLabelText("Training generation"), { target: { value: "first" } });
  await waitFor(() =>
    expect(network.events).toHaveBeenCalledWith({ after: 0, id: "first" }, expect.anything())
  );
  expect(
    within(screen.getByRole("region", { name: "Overall training job" })).queryByLabelText(
      "Training generation"
    )
  ).toBeNull();
  await act(async () => client.clear());
}, 10000);
