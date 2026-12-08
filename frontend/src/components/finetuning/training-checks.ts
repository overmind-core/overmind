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
  title: "Development loss",
  value: (metrics) => finite(metrics.eval_loss),
};

export const DECISION_METRICS: DevelopmentMetric[] = [
  {
    better: "higher",
    count: "hard_label_decisions",
    help: "Share of decisions with one correct answer that the model got right. Higher is better on the same development decisions.",
    id: "hard_label_accuracy",
    percent: true,
    title: "Decision accuracy",
    value: counted("hard_label_accuracy", "hard_label_decisions"),
  },
  {
    better: "lower",
    count: "distribution_decisions",
    help: "Brier score measures how close predicted probabilities are to the target distributions. Lower is better on the same development decisions.",
    id: "brier",
    title: "Probability error · Brier",
    value: counted("brier", "distribution_decisions"),
  },
  {
    better: "lower",
    count: "mean_decisions",
    help: "Average distance between the predicted and target mean scores. Lower is better on the same development decisions.",
    id: "expected_score_mae",
    title: "Mean score error",
    value: counted("expected_score_mae", "mean_decisions"),
  },
];

export const GENERATION_METRICS: DevelopmentMetric[] = [
  {
    better: "higher",
    help: "Share of scored development examples that passed the configured task check. Higher is better on the same examples.",
    id: "pass_rate",
    percent: true,
    title: "Task pass rate",
    value: (metrics) => {
      const generation = metrics.generation as Record<string, unknown> | undefined;
      return (finite(generation?.scored) ?? 0) > 0 ? finite(generation?.pass_rate) : null;
    },
  },
  {
    better: "higher",
    help: "Share of scored development examples with the correct answer. Higher is better on the same examples.",
    id: "accuracy",
    percent: true,
    title: "Task accuracy",
    value: (metrics) => {
      const generation = metrics.generation as Record<string, unknown> | undefined;
      return (finite(generation?.scored) ?? 0) > 0 ? finite(generation?.accuracy) : null;
    },
  },
];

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
