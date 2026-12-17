// @vitest-environment jsdom
// covers: console-logic
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";

import { EvaluationPeek, TrainingPeek } from "./run-preview";

const client = new QueryClient({
  defaultOptions: { queries: { retry: false, staleTime: Infinity } },
});
afterEach(() => {
  cleanup();
  client.clear();
});

it("keeps a zero score distinct from an unscored model and includes the baseline once", () => {
  const selected = {
    group: "pair",
    id: "run",
    project: "project",
    resolvedModel: "openai/gpt-4o",
    status: "completed",
    summary: { rows: 16, score: 0, scored: 16 },
  };
  client.setQueryData(["eval-run", "run"], selected);
  client.setQueryData(["eval-runs", "group", "project", "pair"], {
    results: [
      selected,
      {
        id: "two",
        isBaseline: true,
        modelName: "baseline-model",
        status: "completed",
        summary: { score: 0.8125, trust: { trusted: false } },
      },
      { id: "three", modelName: "candidate", status: "completed", summary: {} },
    ],
  });
  render(
    <QueryClientProvider client={client}>
      <EvaluationPeek id="run" />
    </QueryClientProvider>
  );
  for (const label of ["0%", "16/16 scored", "Baseline", "81%", "Untrusted score", "Not scored"]) {
    expect(screen.getByText(label)).toBeDefined();
  }
});

it("shows ongoing evaluation progress without presenting a preliminary score as final", () => {
  client.setQueryData(["eval-run", "run"], {
    id: "run",
    progress: { done: 4, phase: "scoring", rows: 10 },
    status: "running",
    summary: { score: 1 },
  });
  render(
    <QueryClientProvider client={client}>
      <EvaluationPeek id="run" />
    </QueryClientProvider>
  );
  expect(screen.getByText(/4\/10/)).toBeDefined();
  expect(screen.queryByText("100%")).toBeNull();
});

it("shows training metrics and final output only for successful jobs in a mixed run", () => {
  const output = "modal/ft-72be472d-34f8-44dd-ac1a-d4a2792a8208-0ea8b431/final";
  client.setQueryData(
    ["finetuning-run-jobs", "train"],
    [
      {
        baseModel: "openai/gpt-4o",
        id: "done",
        outputModelName: output,
        progress: {
          judge_evals: [{ aggregate_score: 0.9, kind: "final" }],
          total_steps: 7,
          train_loss: 0.7231,
          trained_steps: 7,
        },
        status: "succeeded",
      },
      {
        baseModel: "candidate",
        id: "busy",
        progress: { total_steps: 9, trained_steps: 3 },
        status: "running",
      },
      {
        baseModel: "other",
        errorMessage: "Invalid dataset",
        id: "failed",
        outputModelName: "unfinished",
        status: "failed",
      },
    ]
  );
  render(
    <QueryClientProvider client={client}>
      <TrainingPeek id="train" />
    </QueryClientProvider>
  );
  expect(screen.getByTitle(output).textContent).toBe("Final checkpoint");
  expect(screen.getByText(/7\/7 steps.*0.7231/)).toBeDefined();
  expect(screen.getByText("90%")).toBeDefined();
  expect(screen.getByText(/3\/9 steps/)).toBeDefined();
  expect(screen.getByText("Invalid dataset")).toBeDefined();
  expect(screen.queryByText(/unfinished/)).toBeNull();
});
