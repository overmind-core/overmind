// @vitest-environment jsdom
// covers: console-logic
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { NEW_CRITERION } from "@/components/evaluations/criteria-card";
import { draftChanges, EvalSetDraftReview } from "./eval-set-draft";
import type { EvalSetDraftNode } from "./types";

const created = vi.fn();
vi.mock("@/client", () => ({
  default: {
    evalSets: {
      evalSetsCreate: (request: unknown) => {
        created(request);
        return Promise.resolve({ id: "new-set", name: "Replies v2" });
      },
    },
  },
}));

afterEach(cleanup);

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

it("saves the reviewed draft as a new set and answers with its id", async () => {
  const onAnswer = vi.fn();
  render(
    <QueryClientProvider client={new QueryClient()}>
      <EvalSetDraftReview answered={false} node={node} onAnswer={onAnswer} sending={false} />
    </QueryClientProvider>
  );
  expect(screen.getByText("Added: Brief")).toBeTruthy();
  expect(screen.getByText("Changed: Tone")).toBeTruthy();

  fireEvent.click(screen.getByRole("button", { name: "Save eval set" }));

  await waitFor(() =>
    expect(onAnswer).toHaveBeenCalledWith("Saved eval set Replies v2.", {
      name: "Replies v2",
      saved: "new-set",
    })
  );
  expect(created).toHaveBeenCalledWith({
    evalSetRequest: expect.objectContaining({
      capability: "capability",
      name: "Replies v2",
      project: "project",
    }),
  });
});
