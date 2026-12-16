// @vitest-environment jsdom
// covers: console-logic
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";

import { DevRunCounts } from "./dev-run-counts";

afterEach(cleanup);

it("shows the recorded model and tool call counts", () => {
  render(<DevRunCounts result={{ usage: { decision_attempts: 4, tool_calls: 11 } }} />);
  expect(screen.getByText("Model calls 4")).toBeTruthy();
  expect(screen.getByText("Tool calls 11")).toBeTruthy();
});

it("stays hidden when the run has no recorded counts", () => {
  const view = render(<DevRunCounts result={{}} />);
  expect(view.container.textContent).toBe("");
});
