// @vitest-environment jsdom
// covers: console-logic
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";

import { parseAnsi, TerminalResult, terminalLines, terminalWindow } from "./terminal-result";

afterEach(cleanup);

const ESC = String.fromCodePoint(27);

it("keeps what a progress bar drew last on each line", () => {
  expect(terminalLines("a\r 10%\r 90%\nb\r\n")).toEqual([" 90%", "b"]);
});

it("carries a colour across lines until it is reset", () => {
  const first = parseAnsi(`${ESC}[31mred`);
  expect(first.spans).toMatchObject([{ color: "red", text: "red" }]);
  const next = parseAnsi(`still${ESC}[0m plain`, first.style);
  expect(next.spans).toMatchObject([
    { color: "red", text: "still" },
    { color: null, text: " plain" },
  ]);
});

it("folds long output to its tail", () => {
  expect(terminalWindow(12, 10, false).foldable).toBe(false);
  expect(terminalWindow(40, 10, false)).toMatchObject({ folded: 30, start: 30 });
  expect(terminalWindow(900, 10, true)).toMatchObject({ dropped: 400, start: 400 });
});

it("shows a running command's output and folds one that passed to its row", () => {
  const { rerender } = render(
    <TerminalResult command="Download dataset" output="45%" status="running" />
  );
  expect(screen.getByText("45%")).toBeTruthy();
  rerender(
    <TerminalResult command="Download dataset" durationMs={61000} output="100%" status="success" />
  );
  expect(screen.queryByText("100%")).toBeNull();
  expect(screen.getByText("1m 01s")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: /Download dataset/ }));
  expect(screen.getByText("100%")).toBeTruthy();
});

it("names the exit code of a failed command and shows no time it was not given", () => {
  render(<TerminalResult command="Download" exitCode={1} output="Disk full" status="failed" />);
  expect(screen.getByText("Exit 1")).toBeTruthy();
  expect(screen.getByText("Disk full")).toBeTruthy();
  expect(screen.queryByText(/\ds$/)).toBeNull();
});
