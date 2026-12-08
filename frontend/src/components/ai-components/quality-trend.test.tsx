// @vitest-environment jsdom
// covers: console-logic
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";

import { QualityTrend } from "./quality-trend";

afterEach(cleanup);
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
