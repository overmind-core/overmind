// @vitest-environment jsdom
// covers: console-logic
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { FlowInterface } from "./flow-interface";

const scrollIntoView = Element.prototype.scrollIntoView;
afterEach(() => {
  cleanup();
  Element.prototype.scrollIntoView = scrollIntoView;
});

it("retains a dynamically declared component output", async () => {
  Element.prototype.scrollIntoView = vi.fn();
  const onChange = vi.fn();
  render(
    <FlowInterface
      disabled={false}
      document={() => ({
        edges: [],
        nodes: [
          {
            config: { ports: { inputs: {}, outputs: { "report.json": "artifact" } } },
            id: "analysis",
            kind: "component",
            notes: "",
            operation: null,
            position: { x: 0, y: 0 },
            title: "Analysis",
          },
        ],
      })}
      onChange={onChange}
    />
  );
  fireEvent.click(screen.getByRole("button", { name: "Inputs & outputs" }));
  fireEvent.click(screen.getByRole("combobox", { name: "Output port" }));
  fireEvent.click(await screen.findByRole("option", { name: "Analysis · report.json" }));
  fireEvent.click(screen.getAllByRole("button", { name: "Add" }).at(-1)!);
  fireEvent.click(screen.getByRole("button", { name: "Apply" }));
  expect(onChange.mock.calls[0][0].outputs).toEqual({
    "analysis_report.json": { node: "analysis", port: "report.json" },
  });
});
