// covers: measured-facts
import { expect, it } from "vitest";

import type { TrainingCheck } from "@/openapi";
import { learningHealth } from "./learning-health";

const checks = (values: number[]): TrainingCheck[] =>
  values.map(
    (value, step) =>
      ({
        attempt: 1,
        coverage: { expected: 100, scored: 100 },
        id: String(step),
        metrics: { eval_loss: value },
        policyFingerprint: "policy",
        sampleFingerprint: "sample",
        state: "completed",
        step,
        stream: "development",
      }) as TrainingCheck
  );

it("uses a window rather than the most recent movement", () => {
  expect(learningHealth(checks([0.8, 0.7, 0.5, 0.51])).label).toBe("Improving");
  expect(learningHealth(checks([0.5, 0.51, 0.7, 0.8])).label).toBe("Regressing");
  expect(learningHealth(checks([0.5, 0.501, 0.5, 0.501])).label).toBe("Plateauing");
  expect(learningHealth(checks([0.5, 0.8, 0.5, 0.8])).label).toBe("Assessing");
});

it("does not infer health from missing or incompatible measurements", () => {
  expect(learningHealth([]).label).toBe("Assessing");
  expect(learningHealth(checks([0.8, 0.6, 0.4])).label).toBe("Assessing");
  for (const change of [
    { sampleFingerprint: "new" },
    { attempt: 2 },
    { state: "failed" },
    { coverage: { expected: 100, scored: 50 } },
  ]) {
    const data = checks([0.8, 0.6, 0.4, 0.3]);
    Object.assign(data[3], change);
    expect(learningHealth(data).label).toBe("Assessing");
  }
});

it("does not hide conflicting task performance behind falling loss", () => {
  const data = checks([0.8, 0.6, 0.4, 0.3]);
  data.forEach((check, i) => {
    check.metrics = {
      ...check.metrics,
      hard_label_accuracy: 0.9 - i * 0.1,
      hard_label_decisions: 100,
    };
  });
  expect(learningHealth(data, "decision_cross_entropy").label).toBe("Assessing");
});
