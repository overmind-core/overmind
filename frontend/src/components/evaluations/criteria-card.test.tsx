// @vitest-environment jsdom
// covers: console-logic

import { useState } from "react";

import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import api from "@/client";
import type { EvalCriterion } from "@/openapi";
import { CriteriaCard } from "./criteria-card";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});
it("shows itemised zero scores and unknown aggregates on read-only cards", () => {
  render(
    <CriteriaCard
      criteria={[{ name: "Correct", source: "Correct?", type: "llm" }]}
      name="Benchmark"
      runs={[
        {
          id: "first",
          label: "Model A",
          summary: { metrics: { Correct: { mean: 0, n: 1 } }, score: 0 },
        },
        {
          id: "second",
          label: "Model B",
          summary: { metrics: { Correct: { mean: 0.75, n: 4 } }, score: 0.75 },
        },
        { id: "third", label: "Model C", summary: null },
      ]}
    />
  );
  for (const [name, score] of [
    ["Model A", "0%"],
    ["Model B", "75%"],
    ["Model C", "Not scored"],
  ]) {
    const row = within(screen.getByRole("row", { name: new RegExp(name) }));
    expect(row.getAllByText(score)).toHaveLength(2);
  }
  expect(screen.queryByRole("combobox")).toBeNull();
  expect(screen.queryByRole("textbox")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: /Correct/ }));
  expect(screen.getByText("Correct?")).toBeTruthy();
  expect(screen.queryByRole("textbox")).toBeNull();
});
it("validates Python without creating an evaluation", async () => {
  const validate = vi
    .spyOn(api.evalSets, "evalSetsValidatePythonCreate")
    .mockResolvedValue({ error: "Imports are not allowed", valid: false });
  const create = vi.spyOn(api.evalSets, "evalSetsCreate");
  render(
    <CriteriaCard
      criteria={[{ name: "Code", source: "import os", type: "deterministic" }]}
      name="Benchmark"
      onChange={() => {}}
    />
  );
  fireEvent.click(screen.getByRole("button", { name: /Code/ }));
  await waitFor(() =>
    expect(screen.getByRole("status").textContent).toBe("Imports are not allowed")
  );
  expect(validate).toHaveBeenCalledWith({ pythonSourceRequest: { source: "import os" } });
  expect(create).not.toHaveBeenCalled();
});

it("preserves answers across type changes and restores a removed criterion", async () => {
  function Editor() {
    const [criteria, setCriteria] = useState<EvalCriterion[]>([
      {
        name: "Correct",
        options: [
          { label: "Fully", score: 1 },
          { label: "Partly", score: 0.5 },
        ],
        output: "multiple_choice",
        source: "Correct?",
        type: "llm",
      },
    ]);
    return <CriteriaCard criteria={criteria} name="Benchmark" onChange={setCriteria} />;
  }
  render(<Editor />);
  fireEvent.click(screen.getByRole("button", { name: /Correct/ }));
  fireEvent.keyDown(screen.getByRole("radio", { name: "Choice" }), { key: "ArrowLeft" });
  expect(screen.getByRole("radio", { name: "Yes or no" }).getAttribute("aria-checked")).toBe(
    "true"
  );
  fireEvent.click(screen.getByRole("radio", { name: "Choice" }));
  expect((screen.getByLabelText("Answer 2") as HTMLInputElement).value).toBe("Partly");
  fireEvent.click(screen.getByRole("button", { name: "Remove" }));
  expect(screen.getByLabelText("Answer 2")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Remove criterion?" }));
  await waitFor(() => expect(screen.queryByLabelText("Answer 2")).toBeNull());
  fireEvent.click(screen.getByRole("button", { name: "Undo" }));
  expect(((await screen.findByLabelText("Answer 2")) as HTMLInputElement).value).toBe("Partly");
});
