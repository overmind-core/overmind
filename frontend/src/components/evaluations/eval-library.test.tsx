// @vitest-environment jsdom
// covers: console-logic
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import api from "@/client";
import type { EvalSet } from "@/openapi";
import { EvalLibrary } from "./eval-library";

const scrollIntoView = Element.prototype.scrollIntoView;
afterEach(() => {
  Element.prototype.scrollIntoView = scrollIntoView;
  cleanup();
  vi.restoreAllMocks();
});
it("keeps the library read-only and commits popup edits only on save", async () => {
  let saved: EvalSet = {
    createdAt: new Date("2026-11-26T00:00:00Z"),
    criteria: [
      {
        name: "Correct",
        options: [
          { label: "Yes", score: 1 },
          { label: "No", score: 0 },
        ],
        output: "yes_no",
        source: "Is the answer correct?",
        type: "llm",
      },
    ],
    id: "benchmark",
    isActive: true,
    name: "Answer quality",
    project: "project",
    rows: [],
    updatedAt: new Date("2026-11-26T00:00:00Z"),
  };
  vi.spyOn(api.evalSets, "evalSetsList").mockImplementation(async () => ({
    count: 1,
    next: null,
    previous: null,
    results: [saved],
  }));
  vi.spyOn(api.evalMatrix, "evalMatrixList").mockResolvedValue({
    count: 0,
    next: null,
    previous: null,
    results: [],
  });
  vi.spyOn(api.evalRuns, "evalRunsList").mockResolvedValue({
    count: 0,
    next: null,
    previous: null,
    results: [],
  });
  const patch = vi
    .spyOn(api.evalSets, "evalSetsPartialUpdate")
    .mockImplementation(async ({ patchedEvalSetRequest }) => {
      saved = { ...saved, ...patchedEvalSetRequest };
      return saved;
    });
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={qc}>
      <EvalLibrary projectId="project" />
    </QueryClientProvider>
  );
  await screen.findByText("Answer quality");
  expect(screen.queryByRole("textbox")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Edit" }));
  let dialog = screen.getByRole("dialog", { name: "Edit benchmark" });
  fireEvent.change(within(dialog).getByLabelText("Benchmark name"), {
    target: { value: "Unsaved name" },
  });
  fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
  expect(patch).not.toHaveBeenCalled();
  expect(screen.queryByText("Unsaved name")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Edit" }));
  dialog = screen.getByRole("dialog", { name: "Edit benchmark" });
  expect((within(dialog).getByLabelText("Benchmark name") as HTMLInputElement).value).toBe(
    "Answer quality"
  );
  fireEvent.click(within(dialog).getByRole("button", { name: /Correct.*Is the answer correct/ }));
  const criterionName = within(dialog).getByLabelText("Criterion 1 name");
  const save = within(dialog).getByRole("button", { name: "Save benchmark" }) as HTMLButtonElement;
  fireEvent.change(criterionName, { target: { value: "" } });
  expect(save.disabled).toBe(true);
  expect(within(dialog).getByText("Enter a name for criterion 1.")).toBeTruthy();
  expect(patch).not.toHaveBeenCalled();
  fireEvent.change(criterionName, { target: { value: "Correct" } });
  expect(save.disabled).toBe(false);
  expect(within(dialog).queryByText("Enter a name for criterion 1.")).toBeNull();
  fireEvent.change(within(dialog).getByLabelText("Benchmark name"), {
    target: { value: "Updated quality" },
  });
  fireEvent.click(within(dialog).getByRole("button", { name: "Save benchmark" }));
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  expect(patch).toHaveBeenCalledWith({
    id: "benchmark",
    patchedEvalSetRequest: { criteria: saved.criteria, name: "Updated quality" },
  });
  expect(await screen.findByText("Updated quality")).toBeTruthy();
  expect(screen.queryByRole("textbox")).toBeNull();
});

it.each([
  false,
  true,
])("combines search and filters and clears them (online=%s)", async (online) => {
  Element.prototype.scrollIntoView = () => {};
  vi.spyOn(api.evalSets, "evalSetsList").mockResolvedValue({
    count: 2,
    next: null,
    previous: null,
    results: [
      {
        createdAt: new Date(),
        criteria: [{ name: "Grounding", source: "Uses supplied evidence", type: "llm" }],
        id: "one",
        isActive: true,
        name: "Answer quality",
        project: "project",
        rows: [],
        updatedAt: new Date(),
      },
      {
        createdAt: new Date(),
        criteria: [
          { name: "Parse", source: "def evaluate(span): return 1", type: "deterministic" },
        ],
        id: "two",
        isActive: false,
        name: "Syntax check",
        project: "project",
        rows: [],
        updatedAt: new Date(),
      },
    ],
  });
  vi.spyOn(api.evalMatrix, "evalMatrixList").mockResolvedValue({
    count: 2,
    next: null,
    previous: null,
    results: [
      {
        createdAt: new Date(),
        definitionSource: "code",
        enabled: true,
        id: "one",
        name: "Answer quality",
        project: "project",
        source: "Uses supplied evidence",
        type: "llm",
        updatedAt: new Date(),
      },
      {
        createdAt: new Date(),
        definitionSource: "code",
        enabled: false,
        id: "two",
        name: "Syntax check",
        project: "project",
        source: "def evaluate(span): return 1",
        type: "deterministic",
        updatedAt: new Date(),
      },
    ],
  });
  vi.spyOn(api.evalRuns, "evalRunsList").mockResolvedValue({
    count: 0,
    next: null,
    previous: null,
    results: [],
  });
  render(
    <QueryClientProvider
      client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
    >
      <EvalLibrary online={online} projectId="project" />
    </QueryClientProvider>
  );
  await screen.findAllByText("Answer quality");
  fireEvent.change(screen.getByRole("searchbox"), { target: { value: "SUPPLIED EVIDENCE" } });
  expect(screen.queryByText("Syntax check")).toBeNull();
  fireEvent.keyDown(screen.getByRole("combobox", { name: "Filter by type" }), { key: "ArrowDown" });
  fireEvent.click(await screen.findByRole("option", { name: "Deterministic" }));
  expect(
    screen.getByText(online ? "No matching evaluations" : "No matching benchmarks")
  ).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Clear filters" }));
  expect(screen.getAllByText("Syntax check").length).toBeGreaterThan(0);
  fireEvent.keyDown(screen.getByRole("combobox", { name: "Filter by status" }), {
    key: "ArrowDown",
  });
  fireEvent.click(await screen.findByRole("option", { name: "Inactive" }));
  expect(screen.queryByText("Answer quality")).toBeNull();
  expect(screen.getAllByText("Syntax check").length).toBeGreaterThan(0);
});
