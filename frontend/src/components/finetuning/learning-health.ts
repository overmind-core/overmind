import type { TrainingCheck } from "@/openapi";
import {
  assessmentValue,
  DECISION_METRICS,
  type DevelopmentMetric,
  finite,
  LOSS,
  STANDARD_METRICS,
} from "./training-checks";

export type LearningHealth = {
  label: "Assessing" | "Improving" | "Plateauing" | "Regressing";
  tone: "neutral" | "success" | "warning" | "error";
  evidence: string;
};

const assessing = (evidence: string): LearningHealth => ({
  evidence,
  label: "Assessing",
  tone: "neutral",
});
const median = (values: number[]) => {
  const sorted = [...values].sort((a, b) => a - b);
  return (sorted[Math.floor((sorted.length - 1) / 2)] + sorted[Math.floor(sorted.length / 2)]) / 2;
};

function metricTrend(checks: TrainingCheck[], metric: DevelopmentMetric) {
  const latest = checks.at(-1)!;
  const generation = metric.id === "pass_rate" || metric.id === "accuracy";
  const sample = (check: TrainingCheck) =>
    generation ? check.facts?.generation_sample_fingerprint : check.sampleFingerprint;
  const valid = (check: TrainingCheck) => {
    const coverage = generation ? check.metrics?.generation : check.coverage;
    return (
      check.state === "completed" &&
      check.attempt === latest.attempt &&
      !!sample(latest) &&
      sample(check) === sample(latest) &&
      !!latest.policyFingerprint &&
      check.policyFingerprint === latest.policyFingerprint &&
      (finite(coverage?.expected) ?? 0) > 0 &&
      coverage?.scored === coverage?.expected &&
      metric.value(check.metrics ?? {}) != null
    );
  };
  const window: TrainingCheck[] = [];
  for (const check of [...checks].reverse()) {
    if (!valid(check) || (window.length && check.step >= window[0].step)) break;
    window.unshift(check);
    if (window.length === 6) break;
  }
  if (window.length < 4) return null;
  const values = window.map((check) => assessmentValue(metric, metric.value(check.metrics ?? {})!));
  const half = Math.floor(values.length / 2);
  const first = median(values.slice(0, half));
  const last = median(values.slice(-half));
  // These are display heuristics, not statistical confidence or task acceptance thresholds.
  const tolerance = metric.percent ? 0.005 : Math.max(Math.abs(first) * 0.01, 0.0001);
  const noise = Math.max(
    ...[values.slice(0, half), values.slice(-half)].map((part) =>
      median(part.map((v) => Math.abs(v - median(part))))
    )
  );
  const delta = (last - first) * (metric.better === "higher" ? 1 : -1);
  const direction =
    Math.abs(delta) > Math.max(tolerance, noise * 2)
      ? Math.sign(delta)
      : Math.max(...values) - Math.min(...values) <= tolerance
        ? 0
        : null;
  const format = (v: number) => (metric.percent ? `${(v * 100).toFixed(1)}%` : v.toFixed(4));
  return {
    direction,
    evidence: `${metric.title}: ${format(first)} → ${format(last)} (early/late medians across ${values.length} comparable checks, steps ${window[0].step}–${latest.step}).`,
  };
}

export function learningHealth(checks: TrainingCheck[], objective?: string): LearningHealth {
  const ordered = checks
    .filter((check) => check.stream === "development")
    .sort((a, b) => a.attempt - b.attempt || a.step - b.step);
  if (!ordered.length) return assessing("No completed development checks available.");
  const decision = objective === "decision_cross_entropy" || objective === "decision_supervised";
  const candidates = decision ? DECISION_METRICS : STANDARD_METRICS;
  const taskMetrics = candidates.filter(
    (metric) => metric.value(ordered.at(-1)!.metrics ?? {}) != null
  );
  const metrics = [...taskMetrics, LOSS];
  const trends = metrics.map((metric) => metricTrend(ordered, metric));
  if (trends.some((trend) => !trend))
    return assessing(
      "Needs at least four complete checks on the same sample, policy and training attempt."
    );
  const measured = trends.filter((trend) => trend != null);
  const evidence = measured.map((trend) => trend.evidence).join(" ");
  const better = measured.some(
    (trend, index) => trend.direction === 1 && metrics[index].id !== "development_gap"
  );
  const worse = measured.some((trend) => trend.direction === -1);
  if (measured.some((trend) => trend.direction == null) || (better && worse))
    return assessing(`Recent measurements are noisy or conflicting. ${evidence}`);
  const loss = taskMetrics.length ? metricTrend(ordered, LOSS) : null;
  if (loss?.direction != null && ((better && loss.direction < 0) || (worse && loss.direction > 0)))
    return assessing(
      `Task performance and development loss disagree. ${evidence} ${loss.evidence}`
    );
  return better
    ? { evidence, label: "Improving", tone: "success" }
    : worse
      ? { evidence, label: "Regressing", tone: "error" }
      : {
          evidence: `${evidence} Within the display tolerance: 0.5 percentage points for rates, 1% for losses/errors (minimum 0.0001).`,
          label: "Plateauing",
          tone: "warning",
        };
}
