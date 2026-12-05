// @vitest-environment jsdom
// covers: console-logic
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { Markdown } from "./markdown";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

it("renders lists and tables and copies fenced code without copying inline code", async () => {
  const writeText = vi.fn().mockResolvedValue(undefined);
  vi.stubGlobal("navigator", { clipboard: { writeText } });
  render(
    <Markdown
      text={
        "## Results\n\nUse `rows` below.\n\n1. Inspect\n2. Train\n\n| Model | Score |\n| --- | --- |\n| A | 0.9 |\n\n```python\nprint(rows)\n```"
      }
    />
  );
  expect(screen.getByRole("heading", { level: 2, name: "Results" })).toBeTruthy();
  expect(screen.getAllByRole("listitem")).toHaveLength(2);
  expect(screen.getByRole("cell", { name: "0.9" })).toBeTruthy();
  expect(screen.getAllByRole("button", { name: "Copy code" })).toHaveLength(1);
  fireEvent.click(screen.getByRole("button", { name: "Copy code" }));
  await screen.findByRole("button", { name: "Copied" });
  expect(writeText).toHaveBeenCalledWith("print(rows)");
});

it("completes partial Markdown while streaming and preserves the completed message", () => {
  const { rerender } = render(<Markdown streaming text="**Checking" />);
  expect(screen.getByText("Checking").closest("strong")).not.toBeNull();
  rerender(<Markdown text="**Checking complete**" />);
  expect(screen.getByText("Checking complete").closest("strong")).not.toBeNull();
  expect(screen.queryByText("Checking")).toBeNull();
});

it("does not load model-provided images or navigate executable links", () => {
  const { container } = render(
    <Markdown
      text={
        "![private](https://example.com/collect)\n\n[unsafe](javascript:alert%281%29)\n\n[runbook](https://example.com/runbook)"
      }
    />
  );
  expect(container.querySelector("img")).toBeNull();
  expect(container.querySelector('a[href^="javascript:"]')).toBeNull();
  expect(screen.getByRole("link", { name: "runbook" }).getAttribute("rel")).toBe(
    "noopener noreferrer"
  );
});

it("opens exact cell citations and leaves unknown cell references inert", () => {
  const onOpen = vi.fn();
  render(
    <Markdown
      resolveCitation={(href) =>
        href === "#cell=cell-1" ? { kind: "Dataset version", onOpen } : undefined
      }
      text="Use [clean rows](cell:cell-1), then [unknown rows](cell:missing)."
    />
  );
  fireEvent.click(screen.getByRole("button", { name: "clean rows" }));
  expect(onOpen).toHaveBeenCalledOnce();
  expect(screen.queryByRole("link", { name: "unknown rows" })).toBeNull();
});
