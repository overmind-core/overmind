// @vitest-environment jsdom
// covers: measured-facts
import { cleanup, renderHook, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { useTrainingSteps } from "./use-training-steps";

const calls = vi.hoisted(() => ({ connect: vi.fn() }));
vi.mock("@/client", () => ({
  default: { finetuningJobs: { finetuningJobsLiveProgressRetrieveRaw: calls.connect } },
}));
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

it("uses reported steps without regressing on duplicates and disconnects when inactive", async () => {
  const signals: AbortSignal[] = [];
  calls.connect.mockImplementation((_request, { signal }) => {
    signals.push(signal);
    return Promise.resolve({
      raw: new Response(
        [7, 8, 7, 101]
          .map(
            (step) =>
              `data: ${JSON.stringify({ attempt: "call", step, total_steps: 100, type: "step" })}\n\n`
          )
          .join("")
      ),
    });
  });
  const view = renderHook(({ enabled }) => useTrainingSteps("run", enabled), {
    initialProps: { enabled: true },
  });
  await waitFor(() => expect(view.result.current?.step).toBe(8));
  view.rerender({ enabled: false });
  expect(view.result.current).toBeUndefined();
  await waitFor(() => expect(signals[0]?.aborted).toBe(true));
});
