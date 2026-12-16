// @vitest-environment jsdom
// covers: measured-facts
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import type { EvalRun, EvalRunRow } from "@/openapi";
import { GeneratedRunResults } from "./generated-run-results";

vi.mock("@/client", () => ({
  default: { evalRunRows: { evalRunRowsList: () => new Promise(() => {}) } },
}));

beforeEach(() => {
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe() {}
      unobserve() {}
      disconnect() {}
    }
  );
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

it("opens all model outputs together, showing their model, score, output and failure state", async () => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, staleTime: Infinity } },
  });
  const runs = ["alpha", "beta", "missing"].map(
    (id) => ({ cell: "cell", id, label: id, status: "completed", summary: {} }) as EvalRun
  );
  const input = { messages: [{ content: "the input", role: "user" }] };
  const samples = [
    {
      id: 1,
      input,
      metrics: { helpful: { reason: "Explains the result", score: 0.8 } },
      output: [
        {
          content: "the full generated answer",
          role: "assistant",
          tool_calls: [{ function: { arguments: '{"outcome":"completed"}', name: "finish" } }],
        },
      ],
      reference: "reference",
      rowIndex: 0,
      run: "alpha",
      score: 0.8,
    },
    {
      error: "Generation failed",
      id: 2,
      input,
      metrics: {},
      output: null,
      reference: "reference",
      rowIndex: 0,
      run: "beta",
      score: null,
    },
  ] as EvalRunRow[];
  for (const run of runs) {
    const results = samples.filter((sample) => sample.run === run.id);
    client.setQueryData(["eval-run-rows", run.id, false], { count: results.length, results });
  }
  render(
    <QueryClientProvider client={client}>
      <GeneratedRunResults runs={runs} />
    </QueryClientProvider>
  );
  fireEvent.click(screen.getByRole("button", { name: "Open alpha output for datapoint 0" }));
  const dialog = within(await screen.findByRole("dialog", { name: "Datapoint 0" }));
  expect(dialog.getByText("the input")).toBeTruthy();
  expect(dialog.getByText("the full generated answer")).toBeTruthy();
  expect(dialog.getByText("finish", { exact: true })).toBeTruthy();
  const modelResult = within(dialog.getByRole("region", { name: "alpha" }));
  expect(modelResult.getByText("alpha")).toBeTruthy();
  expect(modelResult.getByText("80%")).toBeTruthy();
  expect(dialog.getByText("Generation failed")).toBeTruthy();
  expect(dialog.getByText("No result recorded for this model on this datapoint.")).toBeTruthy();
  expect(
    dialog
      .getAllByRole("combobox")
      .every((control) => control.getAttribute("aria-label") === "View format")
  ).toBe(true);
  expect(dialog.getByRole("region", { name: "Model outputs" }).getAttribute("tabindex")).toBe("0");
  fireEvent.click(dialog.getByRole("button", { name: "Close" }));
  client.clear();
});

it("keeps every participant visible when a criterion only has scores for some models", () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const runs = [
    { id: "alpha", label: "Alpha", summary: { metrics: { Correct: { mean: 0, n: 2 } } } },
    { id: "beta", label: "Beta", summary: {} },
  ].map((run) => ({ ...run, status: "completed" }) as EvalRun);
  render(
    <QueryClientProvider client={client}>
      <GeneratedRunResults runs={runs} />
    </QueryClientProvider>
  );
  const comparison = within(screen.getByRole("region", { name: "Run comparison" }));
  expect(comparison.getByRole("button", { name: "Alpha: 0.0%" })).toBeTruthy();
  expect(comparison.getByText("Beta")).toBeTruthy();
  expect(comparison.getByText("Not scored")).toBeTruthy();
  client.clear();
});

it("keeps the rows polled while a run was active during its final fetch", () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const run = { cell: "cell", id: "alpha", label: "alpha", status: "completed", summary: {} };
  const row = { id: 1, input: "in", metrics: {}, output: "out", rowIndex: 0, run: "alpha" };
  client.setQueryData(["eval-run-rows", "alpha", true], { count: 1, results: [row] });
  render(
    <QueryClientProvider client={client}>
      <GeneratedRunResults runs={[run as EvalRun]} />
    </QueryClientProvider>
  );
  expect(screen.getByRole("button", { name: "Open alpha output for datapoint 0" })).toBeTruthy();
  client.clear();
});
