// @vitest-environment jsdom
// covers: console-logic
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { NEW_CRITERION } from "@/components/evaluations/criteria-card";
import { draftChanges, EvalSetDraftReview } from "./eval-set-draft";
import type { EvalSetDraftNode } from "./types";

const created = vi.fn((_request: unknown) =>
  Promise.resolve({ id: "new-set", name: "Replies v2" })
);
vi.mock("@/client", () => ({
  default: { evalSets: { evalSetsCreate: (request: unknown) => created(request) } },
}));

afterEach(() => {
  cleanup();
  created.mockClear();
  window.sessionStorage.clear();
});

const tone = { ...NEW_CRITERION.llm, name: "Tone", source: "Is it polite?" };
const brief = { ...NEW_CRITERION.llm, name: "Brief", source: "Is it short?" };
const node: EvalSetDraftNode = {
  amends: { criteria: [tone], id: "old-set", name: "Replies" },
  capability: "capability",
  criteria: [{ ...tone, source: "Is it kind?" }, brief],
  description: "",
  id: "eval_set",
  name: "Replies v2",
  project: "project",
  type: "EvalSetDraft",
};

it("names what a draft adds, changes and removes by criterion", () => {
  expect(draftChanges([tone, brief], [{ ...tone, source: "Kind?" }])).toEqual({
    added: [],
    changed: ["Tone"],
    removed: ["Brief"],
  });
});

const review = (onAnswer: () => void) =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <EvalSetDraftReview
        answered={false}
        node={node}
        onAnswer={onAnswer}
        sending={false}
        storageKey="draft-call"
      />
    </QueryClientProvider>
  );

it("compares a stored criterion by value, whatever its key order", () => {
  const stored = Object.fromEntries(Object.entries(tone).reverse()) as typeof tone;
  expect(draftChanges([stored], [tone]).changed).toEqual([]);
});

it("saves the reviewed draft as a new set and answers with its id", async () => {
  const onAnswer = vi.fn();
  review(onAnswer);
  expect(screen.getByText("Added: Brief")).toBeTruthy();
  expect(screen.getByText("Changed: Tone")).toBeTruthy();

  fireEvent.click(screen.getByRole("button", { name: "Save eval set" }));

  await waitFor(() =>
    expect(onAnswer).toHaveBeenCalledWith(
      "Saved eval set Replies v2.",
      { name: "Replies v2", saved: "new-set" },
      expect.any(Function)
    )
  );
  expect(created).toHaveBeenCalledWith({
    evalSetRequest: expect.objectContaining({
      capability: "capability",
      name: "Replies v2",
      project: "project",
    }),
  });
});

it("answers with the saved set after a lost reply instead of saving it again", async () => {
  // The reply never reaches the queue, so the card is still unanswered when it remounts.
  const lost = vi.fn();
  review(lost);
  fireEvent.click(screen.getByRole("button", { name: "Save eval set" }));
  await waitFor(() => expect(lost).toHaveBeenCalled());
  cleanup();

  const onAnswer = vi.fn();
  review(onAnswer);
  fireEvent.click(screen.getByRole("button", { name: "Save eval set" }));

  expect(onAnswer).toHaveBeenCalledWith(
    "Saved eval set Replies v2.",
    { name: "Replies v2", saved: "new-set" },
    expect.any(Function)
  );
  expect(created).toHaveBeenCalledTimes(1);
});

it("locks the draft while its save is pending", async () => {
  let finish: (set: { id: string; name: string }) => void = () => undefined;
  created.mockImplementationOnce(() => new Promise((resolve) => (finish = resolve)));
  review(vi.fn());
  expect(screen.getByLabelText("Benchmark name")).toBeTruthy();

  fireEvent.click(screen.getByRole("button", { name: "Save eval set" }));

  await waitFor(() => expect(screen.queryByLabelText("Benchmark name")).toBeNull());
  finish({ id: "new-set", name: "Replies v2" });
});
