// @vitest-environment jsdom
// covers: measured-facts
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { TrainingQuality } from "./training-quality";

const api = vi.hoisted(() => ({ monitoring: vi.fn() }));
vi.mock("@/client", () => ({
  default: { finetuningJobs: { finetuningJobsMonitoringRetrieve: api.monitoring } },
}));
afterEach(cleanup);
it.each([
  "verified",
  "missing",
  "mismatch",
  "unverified",
])("requires a matching verified saved checkpoint: %s", async (selection) => {
  api.monitoring.mockResolvedValue({
    checkpoints:
      selection === "missing"
        ? []
        : [
            {
              attempt: 1,
              identity: selection === "mismatch" ? "wrong" : "saved",
              key: "best",
              selected: true,
              state: "available",
              step: 1,
              verification: { reload_verified: selection !== "unverified" },
            },
          ],
    checks: [1, 0.5, 1.2].map((eval_loss, step) => ({
      attempt: 1,
      coverage: { expected: 10, scored: 10 },
      facts: { checkpoint_identity: step === 1 ? "saved" : String(step) },
      metrics: { eval_loss },
      policyFingerprint: "policy",
      sampleFingerprint: "sample",
      state: "completed",
      step,
      stream: "development",
    })),
    current: { selected_checkpoint: "best" },
    nextOffset: null,
  });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <TrainingQuality jobId="job" status="succeeded" terminal />
    </QueryClientProvider>
  );
  const result = await screen.findByRole("listitem", { name: /Development loss:/ });
  expect(result.getAttribute("aria-label")).toContain(
    selection === "verified" ? "1.0000 starting model, 0.5000 saved model" : "— saved model"
  );
  client.clear();
});
