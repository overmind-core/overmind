// @vitest-environment jsdom
// covers: console-logic
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { QualityTrend } from "./quality-trend";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});
it("lets keyboard users inspect recorded points and return to the latest", () => {
  render(
    <QualityTrend
      color="var(--chart-1)"
      format={String}
      points={[
        { step: 0, value: 0.5 },
        { step: 10, value: 0.3 },
        { step: 20, value: 0.2 },
      ]}
      trend="Improving"
    />
  );
  const graph = screen.getByRole("slider");
  fireEvent.keyDown(graph, { key: "ArrowLeft" });
  expect(graph.getAttribute("aria-valuetext")).toBe("Step 10: 0.3");
  fireEvent.keyDown(graph, { key: "Home" });
  expect(graph.getAttribute("aria-valuetext")).toBe("Step 0: 0.5");
  fireEvent.keyDown(graph, { key: "Escape" });
  expect(graph.getAttribute("aria-valuetext")).toBe("Step 20: 0.2");
});

it("fills the measured chart width without stretching fixed plot coordinates", () => {
  let resize: ((entries: { contentRect: { width: number } }[]) => void) | undefined;
  vi.stubGlobal(
    "ResizeObserver",
    class {
      constructor(callback: typeof resize) {
        resize = callback;
      }
      observe() {}
      disconnect() {}
    }
  );
  render(
    <QualityTrend
      color="var(--chart-1)"
      format={String}
      points={[
        { step: 0, value: 0.5 },
        { step: 20, value: 0.2 },
      ]}
      trend="Improving"
    />
  );
  act(() => resize?.([{ contentRect: { width: 1200 } }]));
  const svg = screen.getByRole("slider").querySelector("svg");
  expect(svg?.getAttribute("viewBox")).toBe("0 0 1200 170");
  expect(svg?.querySelector("line")?.getAttribute("x2")).toBe("1188");
});
