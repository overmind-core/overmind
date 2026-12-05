// @vitest-environment jsdom
// covers: console-logic
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";

import { SwarmRoster } from "./swarm-roster";

afterEach(cleanup);
it("expands agent activity without a working-count section", () => {
  render(
    <SwarmRoster
      workers={[
        {
          activity: "Waiting for a run event",
          detail: "The corrected flow completed",
          id: "operator",
          name: "Experiment operator",
          role: "Flow",
          state: "waiting",
        },
        {
          activity: "Reviewing measurements",
          id: "training",
          name: "Training monitor",
          role: "Training",
          state: "working",
        },
      ]}
    />
  );
  expect(screen.queryByText(/agents working/)).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: /Experiment operator/ }));
  expect(screen.getByText("The corrected flow completed")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: /Experiment operator/ }));
  expect(screen.queryByText("The corrected flow completed")).toBeNull();
  expect(screen.queryByRole("textbox")).toBeNull();
});
