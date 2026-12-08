// @vitest-environment jsdom
// covers: measured-facts
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { TooltipProvider } from "@/components/ui/tooltip";
import { DevelopmentMonitor } from "./development-monitor";

const mocks = vi.hoisted(() => ({ summary: vi.fn() }));
vi.mock("@/client", () => ({
  default: { finetuningJobs: { finetuningJobsMonitoringRetrieve: mocks.summary } },
}));
vi.mock("./finetuning-charts", () => ({
  DirectionalMetricSeriesChart: ({ data }: { data: { step: number; value: number }[] }) => (
    <output aria-label="Validation points">{JSON.stringify(data)}</output>
  ),
}));
afterEach(() => {
  cleanup();
  vi.resetAllMocks();
});

function show(objective?: string) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <TooltipProvider>
        <DevelopmentMonitor
          color="var(--chart-1)"
          jobId="job"
          modelName="Qwen3 0.6B"
          objective={objective}
          status="cancelled"
        />
      </TooltipProvider>
    </QueryClientProvider>
  );
}

it("loads later checks without mixing final-population loss or invalid measurements into the curve", async () => {
  mocks.summary
    .mockResolvedValueOnce({
      checks: [
        { metrics: { eval_loss: 0.7 }, state: "completed", step: 0, stream: "development" },
        { metrics: {}, state: "failed", step: 5, stream: "development" },
        { metrics: { eval_loss: null }, state: "completed", step: 6, stream: "development" },
        { metrics: { eval_loss: Number.NaN }, state: "completed", step: 7, stream: "development" },
        { metrics: { eval_loss: 0.1 }, state: "running", step: 8, stream: "development" },
      ],
      nextOffset: 5,
    })
    .mockResolvedValueOnce({
      checks: [
        { metrics: { eval_loss: 0.4 }, state: "completed", step: 10, stream: "development" },
        { metrics: { eval_loss: 0.2 }, state: "completed", step: 10, stream: "final_development" },
      ],
      nextOffset: null,
    });
  show();
  expect((await screen.findByLabelText("Validation points")).textContent).toBe(
    JSON.stringify([
      { comparableToPrevious: false, step: 0, value: 0.7 },
      { comparableToPrevious: false, step: 10, value: 0.4 },
    ])
  );
  expect(mocks.summary).toHaveBeenNthCalledWith(
    2,
    { id: "job", limit: 100, offset: 5 },
    expect.objectContaining({ signal: expect.any(AbortSignal) })
  );
});

it("shows only measured decision metrics and explains comparable changes", async () => {
  mocks.summary.mockResolvedValue({
    checks: [
      {
        metrics: {
          brier: 0.3,
          distribution_decisions: 40,
          eval_loss: 0.8,
          hard_label_accuracy: 0.5,
          hard_label_decisions: 20,
        },
        policyFingerprint: "policy",
        sampleFingerprint: "sample",
        state: "completed",
        step: 0,
        stream: "development",
      },
      {
        metrics: {
          brier: 0.2,
          distribution_decisions: 40,
          eval_loss: 0.6,
          hard_label_accuracy: 0.7,
          hard_label_decisions: 20,
        },
        policyFingerprint: "policy",
        sampleFingerprint: "sample",
        state: "completed",
        step: 10,
        stream: "development",
      },
    ],
    nextOffset: null,
  });
  show("decision_cross_entropy");
  expect(await screen.findByText("Decision accuracy")).toBeTruthy();
  expect(screen.getByText("Probability error · Brier")).toBeTruthy();
  expect(screen.queryByText("Mean score error")).toBeNull();
  expect(await screen.findAllByLabelText("Validation points")).toHaveLength(3);
});

it("renders a single recorded measurement including zero loss", async () => {
  mocks.summary.mockResolvedValue({
    checks: [{ metrics: { eval_loss: 0 }, state: "completed", step: 0, stream: "development" }],
    nextOffset: null,
  });
  show();
  expect((await screen.findByLabelText("Validation points")).textContent).toBe(
    JSON.stringify([{ comparableToPrevious: false, step: 0, value: 0 }])
  );
});

it("leaves missing development loss unmeasured", async () => {
  mocks.summary.mockResolvedValue({ checks: [], nextOffset: null });
  show();
  expect(await screen.findByText("No development loss recorded")).toBeTruthy();
  expect(screen.queryByLabelText("Validation points")).toBeNull();
});

it("reports a failed history request rather than displaying an empty or partial curve", async () => {
  mocks.summary
    .mockResolvedValueOnce({
      checks: [{ metrics: { eval_loss: 0.7 }, state: "completed", step: 0, stream: "development" }],
      nextOffset: 1,
    })
    .mockRejectedValueOnce(new Error("Validation history unavailable"));
  show();
  expect(await screen.findByText("Validation history unavailable")).toBeTruthy();
  expect(screen.queryByLabelText("Validation points")).toBeNull();
});

it("populates standard-training cards from worker checkpoint measurements", async () => {
  mocks.summary.mockResolvedValue({
    checks: [
      {
        metrics: {
          development_gap: 0.041232,
          eval_loss: 0.488636,
          eval_mean_token_accuracy: 0.819992,
          training_reference_loss: 0.447404,
        },
        state: "completed",
        step: 520,
        stream: "development",
      },
    ],
    nextOffset: null,
  });
  show("assistant_cross_entropy");
  expect(await screen.findAllByLabelText("Validation points")).toHaveLength(3);
  expect(screen.getByText("Development token accuracy")).toBeTruthy();
  expect(screen.getByText("Generalisation gap")).toBeTruthy();
  expect(screen.queryByText("Task pass rate")).toBeNull();
  expect(screen.queryByText("Task accuracy")).toBeNull();
  const values = screen
    .getAllByLabelText("Validation points")
    .map((el) => JSON.parse(el.textContent!)[0].value);
  expect(values).toEqual([0.819992, 0.041232, 0.488636]);
});

it("shows score error for mean-target decision training", async () => {
  mocks.summary.mockResolvedValue({
    checks: [
      {
        attempt: 1,
        metrics: { eval_loss: 0.4, expected_score_mae: 0.3, mean_decisions: 12 },
        state: "completed",
        step: 20,
        stream: "development",
      },
    ],
    nextOffset: null,
  });
  show("decision_supervised");
  expect(await screen.findByText("Mean score error")).toBeTruthy();
  expect(screen.queryByText("Decision accuracy")).toBeNull();
  expect(
    screen.getAllByLabelText("Validation points").map((el) => JSON.parse(el.textContent!)[0].value)
  ).toContain(0.3);
});
