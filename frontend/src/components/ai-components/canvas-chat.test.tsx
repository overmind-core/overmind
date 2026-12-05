// @vitest-environment jsdom
// covers: console-logic
import { useState } from "react";

import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { groupMessages } from "@/components/datasets/workshop-conversation";
import { CursorQuestionsPanel } from "./cursor-questions-panel";
import { useGhostCompletion } from "./ghost-completion";

beforeEach(() =>
  vi.stubGlobal("matchMedia", () => ({
    addEventListener() {},
    matches: true,
    removeEventListener() {},
  }))
);
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

function Composer() {
  const [value, setValue] = useState("");
  const ghost = useGhostCompletion(value, setValue, ["Explore the data for training."]);
  return (
    <div>
      {ghost.layer}
      {ghost.hint}
      <textarea
        aria-label="Draft"
        {...ghost.inputProps}
        onChange={(event) => setValue(event.target.value)}
        value={value}
      />
    </div>
  );
}

it("accepts one word or the full ghost without submitting the draft", () => {
  vi.useFakeTimers();
  render(<Composer />);
  const field = screen.getByRole("textbox");
  field.focus();
  fireEvent.change(field, { target: { value: "Explore" } });
  fireEvent.select(field);
  act(() => vi.advanceTimersByTime(350));
  fireEvent.keyDown(field, { altKey: true, key: "ArrowRight" });
  expect((field as HTMLTextAreaElement).value).toBe("Explore the");
  fireEvent.keyDown(field, { key: "Tab" });
  expect((field as HTMLTextAreaElement).value).toBe("Explore the data for training.");
});

it("dismisses a suggestion and respects a moved caret and composition", () => {
  vi.useFakeTimers();
  render(<Composer />);
  const field = screen.getByRole("textbox") as HTMLTextAreaElement;
  field.focus();
  fireEvent.change(field, { target: { value: "Explore" } });
  fireEvent.select(field);
  act(() => vi.advanceTimersByTime(350));
  fireEvent.keyDown(field, { key: "Escape" });
  fireEvent.keyDown(field, { key: "Tab" });
  expect((field as HTMLTextAreaElement).value).toBe("Explore");
  fireEvent.change(field, { target: { value: "Explore " } });
  fireEvent.select(field);
  act(() => vi.advanceTimersByTime(350));
  field.setSelectionRange(1, 1);
  fireEvent.select(field);
  fireEvent.keyDown(field, { key: "Tab" });
  expect((field as HTMLTextAreaElement).value).toBe("Explore ");
  field.setSelectionRange(8, 8);
  fireEvent.select(field);
  fireEvent.compositionStart(field);
  fireEvent.keyDown(field, { key: "Tab" });
  expect((field as HTMLTextAreaElement).value).toBe("Explore ");
});

const questions = [
  { id: "target", multiSelect: false, options: ["Outcome", "Label"], question: "Which target?" },
  {
    id: "checks",
    multiSelect: true,
    options: ["Missing values", "Duplicates"],
    question: "Which checks?",
  },
];

it("collects choices and free text before submitting and keeps answers after failure", async () => {
  const submit = vi.fn().mockRejectedValue(new Error("offline"));
  render(<CursorQuestionsPanel onSubmit={submit} questions={questions} state="pending" />);
  expect((screen.getByRole("button", { name: "Next" }) as HTMLButtonElement).disabled).toBe(true);
  fireEvent.click(screen.getByRole("button", { name: "Outcome" }));
  fireEvent.click(screen.getByRole("button", { name: "Next" }));
  await screen.findByRole("group", { name: "Which checks?" });
  expect(document.activeElement).toBe(screen.getByRole("heading", { name: "Which checks?" }));
  const panel = screen.getByRole("region", { name: "Agent questions" });
  fireEvent.keyDown(panel, { key: "1" });
  fireEvent.keyDown(panel, { key: "2" });
  fireEvent.change(screen.getByRole("textbox"), { target: { value: "Also check leakage" } });
  await act(async () => fireEvent.click(screen.getByRole("button", { name: "Submit answers" })));
  expect(submit).toHaveBeenCalledWith(
    "Which target?\nOutcome\n\nWhich checks?\nMissing values, Duplicates, Also check leakage"
  );
  expect(screen.getByRole("alert")).toBeTruthy();
  expect((screen.getByRole("textbox") as HTMLTextAreaElement).value).toBe("Also check leakage");
});

it("makes cancelled questions read only", () => {
  render(<CursorQuestionsPanel onSubmit={vi.fn()} questions={questions} state="cancelled" />);
  expect((screen.getByRole("button", { name: "Outcome" }) as HTMLButtonElement).disabled).toBe(
    true
  );
  expect(screen.queryByRole("button", { name: "Submit answers" })).toBeNull();
});

it("keeps questions separate and preserves cancellation after tool activity", () => {
  const groups = groupMessages([
    {
      id: "run:tool",
      revision: 0,
      role: "activity",
      status: "completed",
      text: "Executing Python",
    },
    {
      id: "run:question",
      question: "question",
      questions,
      revision: 0,
      role: "assistant",
      status: "question_pending",
      text: "Questions",
    },
    { id: "run:outcome", revision: 0, role: "assistant", status: "cancelled", text: "Cancelled" },
  ]);
  expect(groups).toHaveLength(3);
  expect(groups[1].questions).toHaveLength(2);
  expect(groups[2].status).toBe("cancelled");
});
