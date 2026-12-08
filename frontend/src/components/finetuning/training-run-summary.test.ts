// covers: measured-facts
import { expect, it } from "vitest";

import type { TrainingCheck } from "@/openapi";
import { runTrend } from "./loss-chart";
import { developmentPoints, LOSS } from "./training-checks";
import { trainingRunSummary } from "./training-run-summary";

it("distinguishes a cancelled run from improving measured learning", () => {
  const checks = [1, 0.8, 0.6, 0.4, 0.3].map((eval_loss, step) => ({
    attempt: 1,
    coverage: { expected: 20, scored: 20 },
    id: String(step),
    metrics: { eval_loss },
    policyFingerprint: "policy",
    sampleFingerprint: "sample",
    state: "completed",
    step,
    stream: "development",
  })) as TrainingCheck[];
  const summary = trainingRunSummary(checks, "cancelled");
  expect(summary.assessment?.label).toBe("Above starting performance");
  expect(summary.reason).toContain("cancelled");
  expect(summary.metrics?.[0]).toMatchObject({ current: "0.3000", previous: "1.0000" });
});

it("does not infer healthy learning from successful execution without measurements", () => {
  expect(trainingRunSummary([], "succeeded").assessment?.label).toBe("Insufficient evidence");
});

function evidence(losses: number[]): TrainingCheck[] {
  return losses.map((eval_loss, step) => ({
    attempt: 1,
    coverage: { expected: 83, scored: 83 },
    id: String(step),
    metrics: {
      brier: eval_loss / 2,
      distribution_decisions: 83,
      eval_loss,
      hard_label_accuracy: 52 / 83,
      hard_label_decisions: 83,
    },
    policyFingerprint: "policy",
    sampleFingerprint: "sample",
    state: "completed",
    step,
    stream: "development",
  })) as TrainingCheck[];
}

it("distinguishes recovery after an early decline from beating the starting model", () => {
  const summary = trainingRunSummary(
    evidence([0.6844, 1.6994, 1.5259, 1.4319, 1.1465, 0.854, 0.8727, 0.8801]),
    "running",
    "decision_supervised"
  );
  expect(summary.assessment?.label).toBe("Below starting performance");
  expect(summary.trendLabel).toBe("Recovering");
  expect(summary.metrics).toEqual(
    expect.arrayContaining([
      expect.objectContaining({
        current: "0.8801",
        id: "eval_loss",
        previous: "0.6844",
        range: [0.6844, 1.6994],
        tone: "error",
      }),
      expect.objectContaining({
        current: "0.4400",
        id: "brier",
        previous: "0.3422",
        tone: "error",
      }),
      expect.objectContaining({
        current: "62.7%",
        id: "hard_label_accuracy",
        previous: "62.7%",
        tone: "neutral",
      }),
    ])
  );
});

it("does not replace the baseline with the first trained checkpoint", () => {
  expect(
    trainingRunSummary(evidence([1, 0.8, 0.6, 0.4, 0.2]).slice(1), "running").assessment?.label
  ).toBe("Insufficient evidence");
});

it("keeps baseline outcome separate from trend before five checkpoints", () => {
  const summary = trainingRunSummary(evidence([1, 0.8]), "running");
  expect(summary.assessment?.label).toBe("Above starting performance");
  expect(summary.trendLabel).toBe("Assessing trend");
});

it("rejects an incomplete baseline and a changed evaluation sample", () => {
  const checks = evidence([1, 0.8, 0.6, 0.4, 0.2]);
  checks[0].coverage = { expected: 83, scored: 20 };
  expect(trainingRunSummary(checks, "succeeded", undefined, checks[4]).assessment?.label).toBe(
    "Insufficient evidence"
  );
  checks[0].coverage = { expected: 83, scored: 83 };
  checks[4].sampleFingerprint = "changed";
  expect(trainingRunSummary(checks, "succeeded", undefined, checks[4]).assessment?.label).toBe(
    "Insufficient evidence"
  );
});

it("waits for completed baseline metrics without crashing on published partial results", () => {
  for (const state of ["running", "failed"] as const) {
    const checks = evidence([1]);
    checks[0].state = state;
    const summary = trainingRunSummary(checks, "running");
    expect(summary.assessment?.label).toBe("Insufficient evidence");
    expect(summary.metrics).toEqual([]);
  }
});

it("does not assign a trend across partial coverage or training attempts", () => {
  const checks = evidence([1, 0.8, 0.6, 0.4, 0.2]);
  checks[2].coverage = { expected: 83, scored: 20 };
  expect(runTrend(developmentPoints(checks, LOSS), "lower")).toBeNull();
  checks[2].coverage = { expected: 83, scored: 83 };
  checks[2].attempt = 2;
  expect(runTrend(developmentPoints(checks, LOSS), "lower")).toBeNull();
});

it("compares the saved checkpoint to baseline while retaining later observations for trend", () => {
  const checks = evidence([1, 0.5, 0.7, 0.9, 1.2]);
  const saved = trainingRunSummary(checks, "succeeded", undefined, checks[1]);
  expect(saved.assessment?.label).toBe("Above starting performance");
  expect(saved.metrics?.find((metric) => metric.id === "eval_loss")).toMatchObject({
    current: "0.5000",
    previous: "1.0000",
    range: [0.5, 1.2],
  });
  expect(trainingRunSummary(checks, "succeeded").assessment?.label).toBe("Insufficient evidence");
  expect(trainingRunSummary(checks, "succeeded").metrics?.[0].current).toBe("—");
});

it("uses standard-training evidence and warns when the positive generalisation gap widens", () => {
  const checks = evidence([1, 0.8, 0.6, 0.5, 0.4]);
  checks.forEach((check, i) => {
    check.metrics = {
      development_gap: 0.01 + i * 0.04,
      eval_loss: check.metrics!.eval_loss,
      eval_mean_token_accuracy: 0.6 + i * 0.05,
      generation: { accuracy: 1, expected: 83, pass_rate: 1, scored: 83 },
    };
  });
  const summary = trainingRunSummary(checks, "running");
  expect(summary.assessment?.label).toBe("Mixed performance");
  expect(summary.metrics?.map((metric) => metric.id)).toEqual([
    "eval_mean_token_accuracy",
    "development_gap",
    "eval_loss",
  ]);
  expect(summary.metrics?.find((metric) => metric.id === "development_gap")?.tone).toBe("error");
});

it("does not claim a quality gain from a shrinking gap or increasingly negative gap", () => {
  for (const gaps of [
    [0.4, 0.3, 0.2, 0.1, 0],
    [0, -0.1, -0.2, -0.3, -0.4],
  ]) {
    const checks = evidence([0.5, 0.5, 0.5, 0.5, 0.5]);
    checks.forEach((check, i) => {
      check.metrics = { development_gap: gaps[i], eval_loss: 0.5, eval_mean_token_accuracy: 0.8 };
    });
    expect(trainingRunSummary(checks, "running").assessment?.label).toBe("No measured gain");
  }
});

it("retains worsening accuracy when a mixed-target run improves its score estimates", () => {
  const checks = evidence([1, 0.8, 0.6, 0.4, 0.2]).map((check, i) => ({
    ...check,
    metrics: {
      ...check.metrics,
      brier: 0.5 - i * 0.05,
      distribution_decisions: 40,
      expected_score_mae: 1 - i * 0.1,
      hard_label_accuracy: 0.9 - i * 0.1,
      hard_label_decisions: 40,
      mean_decisions: 43,
    },
  }));
  const result = trainingRunSummary(checks, "running", "decision_supervised");
  expect(result.assessment?.label).toBe("Mixed performance");
  expect(result.metrics?.find((metric) => metric.id === "hard_label_accuracy")?.tone).toBe("error");
  expect(result.metrics?.find((metric) => metric.id === "expected_score_mae")?.tone).toBe(
    "success"
  );
  const meanOnly = checks.map((check) => ({
    ...check,
    metrics: {
      eval_loss: check.metrics.eval_loss,
      expected_score_mae: check.metrics.expected_score_mae,
      mean_decisions: 83,
    },
  }));
  expect(trainingRunSummary(meanOnly, "running", "decision_supervised").judgement).toContain(
    "predicted scores"
  );
});
