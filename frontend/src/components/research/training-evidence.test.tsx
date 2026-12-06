// @vitest-environment jsdom
// covers: console-logic
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import type { NodeReceipt } from "./document";
import { TrainingEvidence } from "./training-evidence";

const network = vi.hoisted(() => ({ agent: vi.fn(), campaign: vi.fn(), job: vi.fn() }));
vi.mock("@/client", () => ({
  default: {
    finetuningJobs: {
      finetuningJobsLossCurvesRetrieve: async () => ({
        epochs: [],
        train_loss: [],
        valid_loss: [],
      }),
      finetuningJobsRetrieve: network.job,
      finetuningJobsTrainingAgentRetrieve: network.agent,
    },
    trainingCampaigns: { trainingCampaignsRetrieve: network.campaign },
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
  outputs: { model: { campaign: "campaign", job: "second", kind: "model" } },
  result: null,
  revision: 1,
  started_at: null,
  state: "completed",
  tool: "training",
};

it("shows the kept run by default and the agent history of the run a person picks", async () => {
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe() {}
      unobserve() {}
      disconnect() {}
    }
  );
  network.campaign.mockResolvedValue({
    completedAt: new Date(),
    maxTrials: 2,
    selectedJob: "second",
    trials: [
      { index: 1, job: "first", reason: "First run", recipe: {}, status: "succeeded" },
      { index: 2, job: "second", reason: "Lower rate", recipe: {}, status: "succeeded" },
    ],
  });
  network.job.mockImplementation(async ({ id }: { id: string }) => ({
    costUsd: null,
    hyperparameters: {},
    id,
    status: "succeeded",
  }));
  network.agent.mockImplementation(async ({ id }: { id: string }) => ({
    checkpoints: [],
    controls: [],
    reviews: [
      {
        createdAt: new Date("2026-12-03T12:00:00Z"),
        id,
        reason: "check",
        state: "completed",
        step: 10,
        summary: `Reviewed ${id}`,
      },
    ],
  }));
  const client = new QueryClient({ defaultOptions: { queries: { gcTime: 0, retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <TrainingEvidence attempts={[attempt]} view="history" />
    </QueryClientProvider>
  );
  expect(await screen.findByText("Reviewed second")).toBeTruthy();
  fireEvent.change(screen.getByLabelText("Training run"), { target: { value: "first" } });
  expect(await screen.findByText("Reviewed first")).toBeTruthy();
  await waitFor(() =>
    expect(network.agent).toHaveBeenCalledWith({ id: "first" }, expect.anything())
  );
  expect(screen.getByText("Observed cost: Unavailable")).toBeTruthy();
  await act(async () => client.clear());
});
