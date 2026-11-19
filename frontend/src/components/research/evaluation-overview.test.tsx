// @vitest-environment jsdom
// covers: console-logic
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { TooltipProvider } from "@/components/ui/tooltip";
import type { ExperimentBlock, ExperimentDocument } from "./document";
import { EvaluationOverview } from "./evaluation-overview";
import { evaluationContext, evaluationGroups, modelCandidates } from "./node-overview-data";

const node = (id: string, kind: ExperimentBlock["kind"], config = {}): ExperimentBlock => ({
  config,
  id,
  kind,
  notes: "",
  operation: null,
  position: { x: 0, y: 0 },
  title: id,
});
const document: ExperimentDocument = {
  edges: [
    { input: "model", output: "model", source: "Base", target: "Trained" },
    { input: "model", output: "model", source: "Trained", target: "Predictions" },
    { input: "data", output: "development", source: "Development", target: "Predictions" },
    { input: "model", output: "model", source: "Base", target: "Base eval" },
    {
      input: "predictions",
      output: "predictions",
      source: "Predictions",
      target: "Candidate eval",
    },
    { input: "model", output: "model", source: "Trained", target: "Final eval" },
  ],
  nodes: [
    node("Base", "model", { model: "Qwen/Qwen3.5-0.8B" }),
    node("Trained", "train"),
    node("Predictions", "predict"),
    node("Development", "data"),
    node("Base eval", "evaluate"),
    node("Candidate eval", "evaluate", { eval_set: "Tool accuracy" }),
    node("Final eval", "evaluate"),
  ],
};
afterEach(cleanup);
it("groups evaluation work by candidate identity, not the shared base model name", () => {
  expect(evaluationGroups(document).map((group) => group.nodes.map((node) => node.id))).toEqual([
    ["Base eval"],
    ["Candidate eval", "Final eval"],
  ]);
  expect(modelCandidates(document, "Candidate eval")).toEqual([
    { id: "Trained", model: "Qwen/Qwen3.5-0.8B", title: "Trained" },
  ]);
  expect(evaluationContext(document, "Candidate eval")).toEqual({
    datasets: [{ id: "Development", partition: "development", title: "Development" }],
    evaluation: "Tool accuracy",
  });
  expect(evaluationContext(document, "Final eval")).toEqual({
    datasets: [],
    evaluation: undefined,
  });
});
it("shows model rows and exact evaluation inputs, with inline settings per evaluation", () => {
  const select = vi.fn();
  render(
    <TooltipProvider>
      <EvaluationOverview
        document={document}
        onSelect={select}
        projectId="project"
        receipts={[]}
        selected={null}
      />
    </TooltipProvider>
  );
  expect(screen.getByRole("group", { name: "Base eval" })).toBeTruthy();
  expect(screen.getByRole("group", { name: "Candidate eval" })).toBeTruthy();
  expect(screen.getByText("Development")).toBeTruthy();
  expect(screen.getByText("Tool accuracy")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Eval set: Tool accuracy" }));
  expect(select).toHaveBeenCalledWith("Candidate eval");
  expect(screen.queryByText("0%")).toBeNull();
  expect(screen.queryByText("Completed")).toBeNull();
  expect(screen.queryByText("Details")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Dataset: Development" }));
  expect(select).toHaveBeenLastCalledWith("Development");
});
