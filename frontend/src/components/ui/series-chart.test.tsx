// @vitest-environment jsdom
// covers: console-logic
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { MultiSeriesChart } from "@/components/finetuning/loss-chart";
import { SeriesChart } from "./series-chart";

beforeEach(() => {
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe() {}
      unobserve() {}
      disconnect() {}
    }
  );
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockReturnValue({
    bottom: 180,
    height: 180,
    left: 0,
    right: 640,
    toJSON() {},
    top: 0,
    width: 640,
    x: 0,
    y: 0,
  });
});
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it("leaves missing telemetry as a gap while retaining measured zero values and date labels", async () => {
  const { container } = render(
    <SeriesChart
      data={[
        { cost: 0, ts: 1 },
        { cost: 10, ts: 2 },
        { cost: null, ts: 3 },
        { cost: 20, ts: 4 },
        { cost: 0, ts: 5 },
      ]}
      series={[{ color: "var(--cat-1)", id: "cost", name: "Cost" }]}
      valueFormatter={(value) => `$${value}`}
      xFormatter={(value) => `Day ${value}`}
      xKey="ts"
    />
  );
  await waitFor(() => expect(container.querySelector(".recharts-line-curve")).not.toBeNull());
  const path = container.querySelector(".recharts-line-curve")!.getAttribute("d")!;
  expect(path.match(/M/g)).toHaveLength(2);
  expect(path.match(/L/g)).toHaveLength(2);
  expect(screen.getByText("Day 1")).toBeTruthy();
  expect(screen.getByText("Day 5")).toBeTruthy();
  expect(screen.getByText("$20")).toBeTruthy();
});

it("retains Training step labels and connects each experiment's recorded points across different sampling steps", async () => {
  const { container } = render(
    <MultiSeriesChart
      series={[
        {
          color: "var(--cat-1)",
          id: "a",
          name: "First experiment",
          points: [
            { step: 1, value: 2 },
            { step: 3, value: 1 },
          ],
        },
        {
          color: "var(--cat-2)",
          id: "b",
          name: "Second experiment",
          points: [
            { step: 2, value: 3 },
            { step: 4, value: 2 },
          ],
        },
      ]}
    />
  );
  await waitFor(() => expect(container.querySelectorAll(".recharts-line-curve")).toHaveLength(2));
  for (const path of container.querySelectorAll(".recharts-line-curve")) {
    expect(path.getAttribute("d")!.match(/M/g)).toHaveLength(1);
    expect(path.getAttribute("d")!.match(/L/g)).toHaveLength(1);
  }
  expect(screen.getByText("step 1")).toBeTruthy();
  expect(screen.getByText("step 4")).toBeTruthy();
});
