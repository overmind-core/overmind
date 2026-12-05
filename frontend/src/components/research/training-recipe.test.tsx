// @vitest-environment jsdom
// covers: console-logic
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { TrainingRecipe } from "./training-recipe";

const network = vi.hoisted(() => ({ campaign: vi.fn(), job: vi.fn() }));
vi.mock("@/client", () => ({
  default: {
    finetuningJobs: { finetuningJobsRetrieve: network.job },
    trainingCampaigns: { trainingCampaignsRetrieve: network.campaign },
  },
}));
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});
it("shows the recipe the shown run executed and why the campaign chose it", async () => {
  network.campaign.mockResolvedValue({
    completedAt: new Date(),
    maxTrials: 3,
    selectedJob: "selected",
    trials: [
      { index: 1, job: "first", reason: "First run", recipe: {} },
      { index: 2, job: "selected", reason: "Lower the learning rate", recipe: {} },
    ],
  });
  network.job.mockImplementation(async ({ id }: { id: string }) => ({
    hyperparameters:
      id === "selected" ? { learning_rate: 0.0002, n_epochs: 1 } : { learning_rate: 0.001 },
    id,
  }));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <TrainingRecipe campaign="campaign" job="selected" />
    </QueryClientProvider>
  );
  expect(await screen.findByText("0.0002")).toBeTruthy();
  expect(screen.queryByText("0.001")).toBeNull();
  expect(screen.queryByText("Batch size")).toBeNull();
  expect(
    await screen.findByText("Run 2 of up to 3 · Kept run · Lower the learning rate")
  ).toBeTruthy();
  client.clear();
});
