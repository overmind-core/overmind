import apiClient from "@/client";
import type { TrainingCheck, TrainingMonitoring } from "@/openapi";
import type { ComparableMetricPoint } from "./loss-chart";

export async function fetchTrainingMonitoring(
  jobId: string,
  signal?: AbortSignal
): Promise<TrainingMonitoring> {
  const checks: TrainingCheck[] = [];
  let offset: number | null = 0;
  let snapshot: TrainingMonitoring;
  while (offset !== null) {
    const page = await apiClient.finetuningJobs.finetuningJobsMonitoringRetrieve(
      { id: jobId, limit: 100, offset },
      { signal }
    );
    snapshot = page;
    checks.push(...page.checks);
    offset = page.nextOffset;
  }
  return { ...snapshot!, checks };
}

export type DevelopmentMetric = {
  id: string;
  title: string;
  summaryLabel: string;
  help: string;
  better: "higher" | "lower";
  percent?: boolean;
  count?: string;
  value: (metrics: Record<string, unknown>) => number | null;
};

export function finite(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

function counted(key: string, count: string) {
  return (metrics: Record<string, unknown>) =>
    (finite(metrics[count]) ?? 0) > 0 ? finite(metrics[key]) : null;
}

export const LOSS: DevelopmentMetric = {
  better: "lower",
  help: "Loss on the held-out development sample. Lower means a better fit to that sample; final benchmark results are separate.",
  id: "eval_loss",
  summaryLabel: "Prediction error",
  title: "Development loss",
  value: (metrics) => finite(metrics.eval_loss),
};

const MEAN_ERROR: DevelopmentMetric = {
  better: "lower",
  count: "mean_decisions",
  help: "Average distance between the model's predicted score and the target score. Lower is better on the same decisions.",
  id: "expected_score_mae",
  summaryLabel: "Score prediction error",
  title: "Mean score error",
  value: counted("expected_score_mae", "mean_decisions"),
};

export const DECISION_METRICS: DevelopmentMetric[] = [
  {
    better: "higher",
    count: "hard_label_decisions",
    help: "Share of decisions with one correct answer that the model got right. Higher is better on the same development decisions.",
    id: "hard_label_accuracy",
    percent: true,
    summaryLabel: "Decision accuracy",
    title: "Decision accuracy",
    value: counted("hard_label_accuracy", "hard_label_decisions"),
  },
  {
    better: "lower",
    count: "distribution_decisions",
    help: "Brier score measures how close predicted probabilities are to the target distributions. Lower is better on the same development decisions.",
    id: "brier",
    summaryLabel: "Confidence",
    title: "Probability error · Brier",
    value: counted("brier", "distribution_decisions"),
  },
  MEAN_ERROR,
];

export function decisionMetrics(checks: TrainingCheck[]): DevelopmentMetric[] {
  const latest = checks
    .filter((check) => check.state === "completed" && check.stream === "development")
    .sort((a, b) => a.attempt - b.attempt || a.step - b.step)
    .at(-1);
  return (finite(latest?.metrics?.mean_decisions) ?? 0) > 0
    ? [
        MEAN_ERROR,
        (finite(latest?.metrics?.hard_label_decisions) ?? 0) > 0
          ? DECISION_METRICS[0]
          : DECISION_METRICS[1],
      ]
    : DECISION_METRICS.slice(0, 2);
}

export const STANDARD_METRICS: DevelopmentMetric[] = [
  {
    better: "higher",
    help: "Next-token predictions matching the reference response on development examples. This does not measure complete-answer correctness.",
    id: "eval_mean_token_accuracy",
    percent: true,
    summaryLabel: "Prediction accuracy",
    title: "Development token accuracy",
    value: (metrics) => finite(metrics.eval_mean_token_accuracy),
  },
  {
    better: "lower",
    help: "Development loss minus loss on a fixed training sample, both measured in evaluation mode. A persistently widening positive gap can indicate overfitting.",
    id: "development_gap",
    summaryLabel: "Overfitting risk",
    title: "Generalisation gap",
    value: (metrics) => finite(metrics.development_gap),
  },
];

export function assessmentValue(metric: DevelopmentMetric, value: number): number {
  return metric.id === "development_gap" ? Math.max(0, value) : value;
}

export function developmentPoints(
  checks: TrainingCheck[],
  metric: DevelopmentMetric
): ComparableMetricPoint[] {
  const completed = checks
    .filter((check) => check.state === "completed" && check.stream === "development")
    .map((check) => ({ check, value: metric.value(check.metrics ?? {}) }))
    .filter((entry): entry is { check: TrainingCheck; value: number } => entry.value != null)
    .sort((a, b) => a.check.step - b.check.step);
  return completed.map(({ check, value }, index) => {
    const previous = completed[index - 1]?.check;
    const complete = (item: TrainingCheck) => {
      const coverage =
        metric.id === "pass_rate" || metric.id === "accuracy"
          ? (item.metrics?.generation as Record<string, unknown> | undefined)
          : item.coverage;
      return Number(coverage?.expected) > 0 && coverage?.scored === coverage?.expected;
    };
    const sample =
      metric.id === "pass_rate" || metric.id === "accuracy"
        ? (check.facts?.generation_sample_fingerprint as string | undefined)
        : check.sampleFingerprint;
    const previousSample =
      metric.id === "pass_rate" || metric.id === "accuracy"
        ? (previous?.facts?.generation_sample_fingerprint as string | undefined)
        : previous?.sampleFingerprint;
    return {
      comparableToPrevious:
        !!previous &&
        check.attempt === previous.attempt &&
        check.step > previous.step &&
        complete(check) &&
        complete(previous) &&
        !!sample &&
        sample === previousSample &&
        !!check.policyFingerprint &&
        check.policyFingerprint === previous.policyFingerprint,
      step: check.step,
      value,
    };
  });
}

export function developmentLossPoints(checks: TrainingCheck[]) {
  return developmentPoints(checks, LOSS);
}
