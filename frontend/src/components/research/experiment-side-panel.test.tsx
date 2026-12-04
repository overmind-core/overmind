// @vitest-environment jsdom
// covers: console-logic
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";

import { sessionStore } from "@/lib/storage";
import { ExperimentSidePanel } from "./experiment-side-panel";

afterEach(() => {
  cleanup();
  sessionStore.remove("experiment-panel");
});
it("switches views without discarding the chat draft", () => {
  render(
    <ExperimentSidePanel
      activity={<p>Recorded actions</p>}
      chat={<textarea aria-label="Draft" />}
    />
  );
  expect(screen.getByRole("tab", { name: "Agent activity" }).getAttribute("aria-selected")).toBe(
    "true"
  );
  fireEvent.mouseDown(screen.getByRole("tab", { name: "Chat" }), { button: 0 });
  expect(screen.getByRole("tab", { name: "Chat" }).getAttribute("aria-selected")).toBe("true");
  fireEvent.change(screen.getByLabelText("Draft"), { target: { value: "Review this experiment" } });
  fireEvent.mouseDown(screen.getByRole("tab", { name: "Agent activity" }), { button: 0 });
  fireEvent.mouseDown(screen.getByRole("tab", { name: "Chat" }), { button: 0 });
  expect((screen.getByLabelText("Draft") as HTMLTextAreaElement).value).toBe(
    "Review this experiment"
  );
});

it("returns to the chosen panel after visiting the Workshop", () => {
  const panel = (
    <ExperimentSidePanel activity={<p>Recorded actions</p>} chat={<p>Conversation</p>} />
  );
  const view = render(panel);
  fireEvent.mouseDown(screen.getByRole("tab", { name: "Chat" }), { button: 0 });
  view.unmount();
  render(panel);
  expect(screen.getByRole("tab", { name: "Chat" }).getAttribute("aria-selected")).toBe("true");
});
