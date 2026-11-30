// @vitest-environment jsdom
// covers: console-logic
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { TooltipProvider } from "@/components/ui/tooltip";
import { BenchmarkOverview } from "./benchmark-overview";
import { benchmarkRows } from "./benchmark-rows";
import type { ExperimentBlock, ExperimentDocument } from "./document";

const node = (id: string, kind: ExperimentBlock["kind"], config = {}): ExperimentBlock => ({
  config,
  id,
  kind,
  notes: "",
  operation: null,
  position: { x: 0, y: 0 },
  title: id,
});
const benchmark = (id: string, model: string): ExperimentBlock => ({
  ...node(id, "evaluate"),
  operation: {
    arguments: {
      generation: { kind: "rouge", max_new_tokens: 256 },
      participants: [{ key: "reference", kind: "foundation", model }],
    },
    tool: "benchmark",
  },
});
const nodes = [
  benchmark("benchmark-a", "Qwen/Qwen3-0.6B"),
  benchmark("benchmark-b", "Qwen/Qwen3-1.7B"),
  node("final", "qualify"),
];
const document: ExperimentDocument = {
  edges: [
    { input: "data", output: "data", source: "Medical QA", target: "split" },
    ...nodes.flatMap((node) => [
      { input: "model", output: "model", source: "trained", target: node.id },
      {
        input: "data",
        output: node.kind === "qualify" ? "final" : "development",
        source: "split",
        target: node.id,
      },
    ]),
  ],
  nodes: [
    node("Medical QA", "data"),
    node("split", "split"),
    {
      ...node("trained", "train", { model: "meta-llama/Llama-3.2-1B-Instruct" }),
      operation: {
        arguments: {
          arguments: { qualification: { kind: "rouge", max_new_tokens: 256 } },
          operation: "create",
        },
        tool: "training",
      },
    },
    ...nodes,
  ],
};
afterEach(cleanup);

it("shows one row per model and data role while retaining repeated execution identities", () => {
  const rows = benchmarkRows(document, nodes);
  expect(rows).toHaveLength(4);
  expect(
    rows
      .filter((row) => row.candidate?.kind === "trained")
      .map((row) => [row.dataset.partition, row.nodes])
  ).toEqual([
    ["development", ["benchmark-a", "benchmark-b"]],
    ["final", ["final"]],
  ]);
  expect(
    rows.every((row) => row.dataset.title === "Medical QA" && row.suite.title === "ROUGE")
  ).toBe(true);
  const differentProtocol = structuredClone(document);
  differentProtocol.nodes.find((node) => node.id === "benchmark-b")!
    .operation!.arguments.generation = { kind: "rouge", max_new_tokens: 512 };
  expect(
    benchmarkRows(
      differentProtocol,
      differentProtocol.nodes.filter((node) => nodes.some((item) => item.id === node.id))
    )
  ).toHaveLength(5);
});

it("opens benchmark settings and data while keeping models read-only", () => {
  const select = vi.fn(),
    edit = vi.fn();
  const client = new QueryClient();
  render(
    <QueryClientProvider client={client}>
      <TooltipProvider>
        <BenchmarkOverview document={document} nodes={nodes} onEdit={edit} onSelect={select} />
      </TooltipProvider>
    </QueryClientProvider>
  );
  const table = screen.getByRole("table", { name: "Benchmark entries" });
  expect(
    within(table)
      .getAllByRole("columnheader")
      .map((cell) => cell.textContent)
  ).toEqual(["Model", "Eval / benchmark set", "Dataset"]);
  expect(within(table).getAllByRole("row")).toHaveLength(5);
  expect(screen.queryByRole("button", { name: /^Model:/ })).toBeNull();
  const modelRow = screen.getByLabelText("Model: Qwen/Qwen3-1.7B").closest("tr")!;
  fireEvent.click(within(modelRow).getByRole("button", { name: "Benchmark: ROUGE" }));
  expect(edit).toHaveBeenCalledWith("benchmark-b");
  const final = screen
    .getByRole("button", { name: "Dataset: Medical QA · Final holdout" })
    .closest("tr")!;
  fireEvent.click(within(final).getByRole("button", { name: "Benchmark: ROUGE" }));
  expect(edit).toHaveBeenLastCalledWith("final");
  fireEvent.click(within(final).getByRole("button", { name: /Dataset:/ }));
  expect(select).toHaveBeenLastCalledWith("split");
  client.clear();
});
