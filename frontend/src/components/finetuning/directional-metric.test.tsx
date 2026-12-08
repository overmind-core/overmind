// @vitest-environment jsdom
// covers: measured-facts
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";

import { DirectionalMetricSeriesChart } from "./loss-chart";
import { assessmentValue, STANDARD_METRICS } from "./training-checks";

afterEach(cleanup);
it("keeps negative gap measurements visible without claiming reduced overfitting", () => {
  const metric = STANDARD_METRICS.find((item) => item.id === "development_gap")!;
  const points = [0, -0.1, -0.2, -0.3, -0.4].map((value, step) => ({
    comparableToPrevious: step > 0,
    step,
    value,
  }));
  render(
    <DirectionalMetricSeriesChart
      assessmentData={points.map((point) => ({
        ...point,
        value: assessmentValue(metric, point.value),
      }))}
      better="lower"
      data={points}
      name="Model"
    />
  );
  expect(screen.getByText("No clear trend")).toBeTruthy();
  expect(screen.getByText("-0.4000")).toBeTruthy();
  expect(screen.queryByText("Improving")).toBeNull();
});
