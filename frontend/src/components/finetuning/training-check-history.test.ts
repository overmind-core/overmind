// covers: measured-facts
import { expect, it } from "vitest";

import type { TrainingCheck } from "@/openapi";
import { trainingCheckHistory } from "./training-check-history";

function check(step: number, loss: number, overrides: Partial<TrainingCheck> = {}): TrainingCheck {
  return {
    attempt: 1,
    completedAt: new Date(2026, 0, 1, 0, step),
    coverage: { expected: 256, scored: 256 },
    id: `check-${step}`,
    metrics: { eval_loss: loss },
    policyFingerprint: "policy",
    sampleFingerprint: "sample",
    state: "completed",
    step,
    stream: "development",
    ...overrides,
  } as TrainingCheck;
}

it("keeps every development increment and assesses successive comparable checks", () => {
  const entries = trainingCheckHistory([
    check(0, 0.5),
    check(20, 0.3),
    check(40, 0.4),
    check(60, 0.4),
    check(80, 0.2, { stream: "final_development" }),
  ]);
  expect(entries.map((entry) => entry.assessment?.label)).toEqual([
    "Starting point",
    "Improved",
    "Improved",
    "Improved",
  ]);
  expect(entries[2].details).toEqual([]);
});

it.each([
  { sampleFingerprint: "different" },
  { policyFingerprint: "different" },
  { attempt: 2 },
  { state: "failed" },
  { coverage: { expected: 256, scored: 100 } },
  { coverage: null },
  { metrics: {} },
  { metrics: { eval_loss: Number.NaN } },
])("does not assign a favorable trend to incomparable or incomplete evidence: %j", (overrides) => {
  const entries = trainingCheckHistory([check(0, 0.5), check(20, 0.1, overrides)]);
  expect(entries[1].assessment?.label).toBe("Checking progress");
});

it("reports conflicting task metrics as mixed instead of averaging them into a good score", () => {
  const entries = trainingCheckHistory(
    Array.from({ length: 5 }, (_, step) =>
      check(step, 0.5 - step * 0.05, {
        metrics: {
          eval_loss: 0.5 - step * 0.05,
          hard_label_accuracy: 0.8 - step * 0.05,
          hard_label_decisions: 256,
        },
      })
    ),
    "decision_cross_entropy"
  );
  expect(entries[4].assessment?.label).toBe("Mixed");
  expect(entries[4].reason).toContain("no clear overall improvement");
});

it("retains measured values at baseline and only compares compatible measurements", () => {
  const entries = trainingCheckHistory([
    check(0, 0.5),
    check(20, 0.3),
    check(40, 0.2, { sampleFingerprint: "different" }),
  ]);
  expect(entries.map((entry) => entry.metrics?.[0])).toEqual([
    { current: "0.5000", id: "eval_loss", label: "Prediction error", previous: undefined },
    {
      current: "0.3000",
      id: "eval_loss",
      label: "Prediction error",
      previous: "0.5000",
      tone: "success",
    },
    { current: "0.2000", id: "eval_loss", label: "Prediction error", previous: undefined },
  ]);
});

it("colours comparable step changes by metric direction and leaves unchanged values neutral", () => {
  const entries = trainingCheckHistory([check(0, 0.5), check(20, 0.7), check(40, 0.7)]);
  expect(entries.map((entry) => entry.metrics?.[0].tone)).toEqual([undefined, "error", "neutral"]);
});

it("keeps an improving prefix despite a worse checkpoint and never uses later evidence", () => {
  const checks = [1, 0.8, 0.6, 0.4, 0.2, 0.3].map((loss, step) => check(step, loss));
  const entries = trainingCheckHistory(checks);
  expect(entries[5].assessment?.label).toBe("Improving");
  expect(entries[5].metrics?.[0].tone).toBe("error");
  const extended = trainingCheckHistory([...checks, check(6, 9), check(7, 12)]);
  expect(extended.slice(0, entries.length)).toEqual(entries);
  expect(
    trainingCheckHistory([...checks, check(6, 0.1, { attempt: 2 })]).at(-1)?.assessment?.label
  ).toBe("Checking progress");
});

it("uses the same baseline and recovery judgement for each prefix and the overall run", () => {
  const checks = [0.6844, 1.6994, 1.5259, 1.4319, 1.1465, 0.854, 0.8727, 0.8801].map((loss, step) =>
    check(step, loss)
  );
  const entries = trainingCheckHistory(checks);
  expect(entries.at(-1)?.assessment?.label).toBe("Recovering");
  expect(entries[1].assessment?.label).toBe("Worse");
  expect(trainingCheckHistory([...checks, check(8, 0.3)]).slice(0, entries.length)).toEqual(
    entries
  );
});

it("uses plain direction tags for worsening and unclear runs", () => {
  const worsening = trainingCheckHistory([1, 2, 3, 4, 5].map((loss, step) => check(step, loss)));
  expect(worsening.at(-1)?.assessment).toEqual({ label: "Worsening", tone: "error" });

  const unclear = trainingCheckHistory([1, 1, 1, 1, 1].map((loss, step) => check(step, loss)));
  expect(unclear.at(-1)?.assessment).toEqual({ label: "No clear direction", tone: "neutral" });
});
