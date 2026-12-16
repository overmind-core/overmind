// @vitest-environment jsdom
// covers: measured-facts
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import type { ExperimentSnapshot } from "./job-snapshot";
import { TrainingExecutionLogView } from "./training-execution-log";

const calls = vi.hoisted(() => ({ connect: vi.fn() }));
vi.mock("@/client", () => ({
  default: { finetuningJobs: { finetuningJobsExecutionLogRetrieveRaw: calls.connect } },
}));
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

it("replaces streamed tails without duplicates and disconnects when collapsed", async () => {
  const signals: AbortSignal[] = [];
  calls.connect.mockImplementation((_request, { signal }) => {
    signals.push(signal);
    const snapshot = {
      output: "Step 1\nStep 2\n",
      status: "running",
      truncated: false,
      type: "log",
      unavailable: false,
    };
    return Promise.resolve({
      raw: new Response(
        `data: ${JSON.stringify(snapshot)}\n\ndata: ${JSON.stringify(snapshot)}\n\n`
      ),
    });
  });
  const props = {
    output: "Preparing",
    replaying: false,
    snapshot: { job: { id: "run", status: "running" } } as ExperimentSnapshot,
  };
  const view = render(<TrainingExecutionLogView {...props} open />);
  await screen.findByText("Step 2");
  expect(screen.getAllByText("Step 1")).toHaveLength(1);
  view.rerender(<TrainingExecutionLogView {...props} open={false} />);
  await waitFor(() => expect(signals[0]?.aborted).toBe(true));
  view.rerender(<TrainingExecutionLogView {...props} open />);
  await waitFor(() => expect(calls.connect).toHaveBeenCalledTimes(2));
  expect(screen.getAllByText("Step 2")).toHaveLength(1);
});
