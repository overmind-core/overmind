// @vitest-environment jsdom
// covers: console-logic
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { SpendBreakdown } from "./spend-breakdown";

vi.mock("@/client", () => ({
  default: {
    billing: {
      billingUsageRetrieve: vi.fn(async ({ days }: { days: number }) => ({
        days,
        fromDate: new Date("2026-12-01T00:00:00Z"),
        records: [
          {
            day: new Date("2026-12-01T00:00:00Z"),
            label: "Research",
            service: "research",
            spentUsd: "2",
          },
          {
            day: new Date("2026-12-01T00:00:00Z"),
            label: "Fine-tuned inference",
            service: "inference-ft-model",
            spentUsd: "3",
          },
          {
            day: new Date("2026-12-01T00:00:00Z"),
            label: days === 7 ? "Training" : "Inference",
            service: days === 7 ? "finetuning-job" : "inference",
            spentUsd: "10",
          },
        ],
      })),
    },
  },
}));
afterEach(cleanup);
it("clears a service filter when changing the reporting period", async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <SpendBreakdown />
    </QueryClientProvider>
  );
  fireEvent.click(await screen.findByRole("button", { name: /^Inference/ }));
  fireEvent.click(screen.getByRole("button", { name: "7d" }));
  await screen.findByRole("button", { name: /^Training/ });
  expect(screen.getByText(/All services/)).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "30d" }));
  expect(
    (await screen.findByRole("button", { name: /^Inference/ })).getAttribute("aria-pressed")
  ).toBe("false");
  client.clear();
});

it("keeps GPU dollar totals separate from other service credits", async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <SpendBreakdown />
    </QueryClientProvider>
  );
  fireEvent.click(await screen.findByRole("button", { name: "7d" }));
  await screen.findByRole("button", { name: /^Training.*\$10\.00/ });
  expect(screen.getByText("$13.00")).toBeTruthy();
  expect(screen.getByText("GPU")).toBeTruthy();
  expect(screen.getAllByLabelText("200 credits").length).toBeGreaterThan(0);
  expect(screen.queryByLabelText("1,500 credits")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: /^Training.*\$10\.00/ }));
  expect(screen.queryByText("$13.00")).toBeNull();
  expect(screen.getAllByText("$10.00").length).toBeGreaterThan(0);
  client.clear();
});
