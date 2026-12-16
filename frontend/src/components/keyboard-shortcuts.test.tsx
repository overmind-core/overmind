// @vitest-environment jsdom
// covers: console-logic
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { KeyboardShortcuts } from "./keyboard-shortcuts";

beforeEach(() => {
  vi.spyOn(navigator, "platform", "get").mockReturnValue("MacIntel");
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});
const pages = [
  { label: "Training", to: "/training" },
  { label: "Datasets", to: "/datasets" },
];

it("navigates with Command plus a letter and ignores the former G sequence", () => {
  const navigate = vi.fn();
  render(<KeyboardShortcuts onNavigate={navigate} pages={pages} />);
  fireEvent.keyDown(document.body, { key: "g" });
  fireEvent.keyDown(document.body, { key: "t" });
  expect(navigate).not.toHaveBeenCalled();
  expect(fireEvent.keyDown(document.body, { key: "u", metaKey: true })).toBe(false);
  expect(navigate).toHaveBeenCalledExactlyOnceWith("/training");
});

it("preserves editing, modal controls and modified system combinations", () => {
  const navigate = vi.fn();
  render(
    <>
      <KeyboardShortcuts onNavigate={navigate} pages={pages} />
      <input aria-label="Draft" />
    </>
  );
  fireEvent.keyDown(screen.getByRole("textbox"), { key: "u", metaKey: true });
  for (const extra of [
    { isComposing: true },
    { repeat: true },
    { shiftKey: true },
    { altKey: true },
    { ctrlKey: true },
  ]) {
    fireEvent.keyDown(document.body, { key: "u", metaKey: true, ...extra });
  }
  const dialog = document.createElement("div");
  dialog.setAttribute("role", "dialog");
  document.body.append(dialog);
  fireEvent.keyDown(document.body, { key: "u", metaKey: true });
  dialog.remove();
  expect(navigate).not.toHaveBeenCalled();
});

it("shows badges only while Command is held without moving focus", () => {
  vi.spyOn(navigator, "platform", "get").mockReturnValue("MacIntel");
  render(
    <>
      <KeyboardShortcuts onNavigate={vi.fn()} pages={pages} />
      <button data-shortcut="⌘K" type="button">
        Search
      </button>
    </>
  );
  const button = screen.getByRole("button");
  vi.spyOn(button, "getBoundingClientRect").mockReturnValue({
    bottom: 40,
    height: 30,
    left: 10,
    right: 110,
    toJSON: () => ({}),
    top: 10,
    width: 100,
    x: 10,
    y: 10,
  });
  button.focus();
  fireEvent.keyDown(button, { key: "Meta", metaKey: true });
  expect(screen.getByText("⌘K")).toBeTruthy();
  expect(document.activeElement).toBe(button);
  fireEvent.keyUp(button, { key: "Meta", metaKey: false });
  expect(screen.queryByText("⌘K")).toBeNull();
  fireEvent.keyDown(button, { key: "Meta", metaKey: true });
  fireEvent.blur(window);
  expect(screen.queryByText("⌘K")).toBeNull();
});

it("uses Control off Mac and never navigates to unavailable pages", () => {
  vi.spyOn(navigator, "platform", "get").mockReturnValue("Win32");
  const navigate = vi.fn();
  render(<KeyboardShortcuts onNavigate={navigate} pages={pages} />);
  fireEvent.keyDown(document.body, { key: "u", metaKey: true });
  fireEvent.keyDown(document.body, { ctrlKey: true, key: "s" });
  expect(navigate).not.toHaveBeenCalled();
  fireEvent.keyDown(document.body, { ctrlKey: true, key: "d" });
  expect(navigate).toHaveBeenCalledExactlyOnceWith("/datasets");
});
