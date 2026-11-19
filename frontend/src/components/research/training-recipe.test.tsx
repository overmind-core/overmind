// @vitest-environment jsdom
// covers: console-logic
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { TrainingRecipe } from "./training-recipe";

const retrieve = vi.hoisted(() => vi.fn());
vi.mock("@/client", () => ({
  default: { trainingCampaigns: { trainingCampaignsRetrieve: retrieve } },
}));
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});
it("shows the accepted recipe for the retained job rather than the campaign's latest trial", async () => {
  retrieve.mockResolvedValue({
    record: {
      trials: [
        { accepted_recipe: { learning_rate: 0.0002, n_epochs: 1 }, job: "selected" },
        { accepted_recipe: { learning_rate: 0.001, n_epochs: 8 }, job: "later" },
      ],
    },
  });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <TrainingRecipe campaign="campaign" job="selected" />
    </QueryClientProvider>
  );
  expect(await screen.findByText("0.0002")).toBeTruthy();
  expect(screen.queryByText("0.001")).toBeNull();
  expect(screen.queryByText("Batch size")).toBeNull();
  client.clear();
});
