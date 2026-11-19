// @vitest-environment jsdom
// covers: console-logic
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { TooltipProvider } from "@/components/ui/tooltip";
import { NativeEvaluationAssets } from "./native-evaluation-assets";

vi.mock("@tanstack/react-router", () => ({
  Link: ({ children, params, search, to, ...rest }: Record<string, unknown>) => (
    <a
      data-params={JSON.stringify(params)}
      data-search={JSON.stringify(search)}
      href={String(to)}
      {...rest}
    >
      {children as React.ReactNode}
    </a>
  ),
}));
const retrieve = vi.hoisted(() => vi.fn());
vi.mock("@/client", () => ({
  default: { nativeEvaluations: { nativeEvaluationsRetrieve: retrieve } },
}));
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});
it.each([
  [undefined, "Decision benchmarks"],
  [{ kind: "tool_calls" }, "Tool-use benchmarks"],
  [{ kind: "rouge" }, "ROUGE benchmarks"],
  [{ kind: "unknown" }, "Benchmark tests"],
])("keeps benchmark tests separate from the frozen dataset for %j", async (generation, label) => {
  retrieve.mockResolvedValue({
    config: { generation, participants: [] },
    error: "",
    finalSuite: {
      datasetId: "dataset",
      datasetName: "Reserved cases",
      id: "final-cell",
      title: "Final qualification",
      version: "1.3",
    },
    id: "qualification",
    results: null,
    state: "completed",
  });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <TooltipProvider>
        <NativeEvaluationAssets id="qualification" projectId="project" />
      </TooltipProvider>
    </QueryClientProvider>
  );
  expect(await screen.findByText("Reserved cases")).toBeTruthy();
  expect(screen.queryByText("Final qualification · v1.3")).toBeNull();
  expect(retrieve).toHaveBeenCalledExactlyOnceWith({ id: "qualification" });
  expect(screen.queryByRole("button", { name: "Results" })).toBeNull();
  const dataset = screen.getByRole("link", { name: "Dataset: Reserved cases" });
  const benchmark = screen.getByRole("link", { name: `Eval set: ${label}` });
  expect(JSON.parse(dataset.getAttribute("data-search")!)).toEqual({
    cell: "final-cell",
    projectId: "project",
  });
  expect(JSON.parse(dataset.getAttribute("data-params")!)).toEqual({ datasetId: "dataset" });
  expect(benchmark.getAttribute("href")).toBe("/evaluations/runs/$runId");
  expect(JSON.parse(benchmark.getAttribute("data-search")!)).toEqual({
    format: "decision",
    projectId: "project",
  });
  expect(JSON.parse(benchmark.getAttribute("data-params")!)).toEqual({ runId: "qualification" });
  client.clear();
});
