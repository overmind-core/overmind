// @vitest-environment jsdom
// covers: console-logic
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { NotifyWhenDone } from "./notify-when-done";

beforeEach(() => {
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe() {}
      disconnect() {}
    }
  );
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

it("enables Slack on the first press and waits for saved state", () => {
  const change = vi.fn();
  const props = {
    available: true,
    enabled: false,
    onChange: change,
    onConnect: vi.fn(),
    phase: "running" as const,
  };
  const view = render(<NotifyWhenDone {...props} />);
  fireEvent.pointerDown(screen.getByRole("button", { name: "Notify me when it's done" }), {
    button: 0,
    ctrlKey: false,
  });
  expect(change).toHaveBeenCalledWith(true);
  expect(screen.queryByRole("menu")).toBeNull();
  view.rerender(<NotifyWhenDone {...props} enabled />);
  expect(screen.getByRole("button", { name: "Notifying in Slack. Change how" })).toBeTruthy();
});

it("does not claim to be subscribed when Slack is unavailable", () => {
  const change = vi.fn();
  render(
    <NotifyWhenDone
      available={false}
      enabled={false}
      onChange={change}
      onConnect={vi.fn()}
      phase="running"
    />
  );
  fireEvent.pointerDown(screen.getByRole("button", { name: "Notify me when it's done" }), {
    button: 0,
    ctrlKey: false,
  });
  expect(change).not.toHaveBeenCalled();
  expect(screen.getByRole("menuitem", { name: "Connect Slack" })).toBeTruthy();
});

it("uses the recorded completion time and hides opt-in after completion", () => {
  render(
    <NotifyWhenDone
      available
      completedAt="2026-12-02T12:03:00Z"
      enabled
      onChange={vi.fn()}
      onConnect={vi.fn()}
      phase="done"
      startedAt="2026-12-02T12:00:00Z"
    />
  );
  expect(screen.getAllByText("Done in 3 min").length).toBeGreaterThan(0);
  expect(screen.queryByRole("button", { name: /Notify me/ })).toBeNull();
});

it.each([
  ["blocked", "Blocked"],
  ["cancelled", "Cancelled"],
  ["unmet", "Incomplete"],
  ["exhausted", "Limit reached"],
] as const)("does not present %s work as running or offer completion notifications", (phase, label) => {
  render(
    <NotifyWhenDone
      available
      enabled={false}
      onChange={vi.fn()}
      onConnect={vi.fn()}
      phase={phase}
      startedAt="2026-12-02T12:00:00Z"
    />
  );
  expect(screen.getAllByText(label).length).toBeGreaterThan(0);
  expect(screen.queryByText(/Running for/)).toBeNull();
  expect(screen.queryByRole("button", { name: /Notify me/ })).toBeNull();
});
