import type { MonitorEvent } from "@/components/research/monitor-data";
import type { TrainingCheck } from "@/openapi";
import {
  assessmentValue,
  DECISION_METRICS,
  finite,
  LOSS,
  STANDARD_METRICS,
} from "./training-checks";
import { trainingRunSummary } from "./training-run-summary";

export function trainingCheckHistory(checks: TrainingCheck[], objective?: string): MonitorEvent[] {
  const decision = objective === "decision_cross_entropy" || objective === "decision_supervised";
  const candidates = [...(decision ? DECISION_METRICS : STANDARD_METRICS), LOSS];
  const ordered = checks
    .filter((check) => check.stream === "development")
    .sort((a, b) => a.attempt - b.attempt || a.step - b.step);
  return ordered.map((check, index) => {
    const previous = ordered[index - 1];
    const metrics: NonNullable<MonitorEvent["metrics"]> = [];
    for (const metric of candidates) {
      const value = metric.value(check.metrics ?? {});
      const before = metric.value(previous?.metrics ?? {});
      if (value == null && before == null) continue;
      const generation = metric.id === "pass_rate" || metric.id === "accuracy";
      const sample = generation
        ? check.facts?.generation_sample_fingerprint
        : check.sampleFingerprint;
      const previousSample = generation
        ? previous?.facts?.generation_sample_fingerprint
        : previous?.sampleFingerprint;
      const coverage = generation ? check.metrics?.generation : check.coverage;
      const previousCoverage = generation ? previous?.metrics?.generation : previous?.coverage;
      const complete = (coverage: Record<string, unknown> | null | undefined) =>
        (finite(coverage?.expected) ?? 0) > 0 && coverage?.scored === coverage?.expected;
      const comparable =
        check.state === "completed" &&
        previous?.state === "completed" &&
        check.attempt === previous.attempt &&
        check.step > previous.step &&
        !!sample &&
        sample === previousSample &&
        !!check.policyFingerprint &&
        check.policyFingerprint === previous.policyFingerprint &&
        complete(coverage) &&
        complete(previousCoverage) &&
        value != null &&
        before != null;
      const format = (number: number) =>
        `${(number * (metric.percent ? 100 : 1)).toFixed(metric.percent ? 1 : 4)}${metric.percent ? "%" : ""}`;
      if (value != null) {
        metrics.push({
          current: format(value),
          id: metric.id,
          label: metric.summaryLabel,
          previous: comparable ? format(before) : undefined,
        });
      }
      if (!comparable) continue;
      const delta = Number(
        (
          (assessmentValue(metric, value) - assessmentValue(metric, before)) *
          (metric.percent ? 100 : 1)
        ).toFixed(metric.percent ? 1 : 4)
      );
      const direction =
        delta === 0 ? 0 : (metric.better === "higher" ? delta : -delta) > 0 ? 1 : -1;
      metrics[metrics.length - 1].tone =
        direction > 0 ? "success" : direction < 0 ? "error" : "neutral";
    }
    const summary = trainingRunSummary(ordered.slice(0, index + 1), "running", objective);
    const baseline = check.step === 0 && check.state === "completed";
    const pending =
      check.state !== "completed" || summary.assessment?.label === "Insufficient evidence";
    const trend = summary.trendLabel;
    const assessment: NonNullable<MonitorEvent["assessment"]> = baseline
      ? { label: "Starting point", tone: "neutral" }
      : pending
        ? { label: "Checking progress", tone: "neutral" }
        : trend === "Assessing trend"
          ? {
              label:
                summary.assessment!.label === "Above starting performance"
                  ? "Improved"
                  : summary.assessment!.label === "Below starting performance"
                    ? "Worse"
                    : summary.assessment!.label === "Mixed performance"
                      ? "Mixed"
                      : "No measured gain",
              tone: summary.assessment!.tone,
            }
          : trend === "Improving"
            ? { label: "Improving", tone: "done" }
            : trend === "Recovering"
              ? { label: "Recovering", tone: "warn" }
              : trend === "Worsening"
                ? { label: "Worsening", tone: "error" }
                : trend === "Mixed trends"
                  ? { label: "Mixed", tone: "warn" }
                  : { label: "No clear direction", tone: "neutral" };
    return {
      actor: "Training monitor",
      assessment,
      at: check.completedAt ?? check.observedAt ?? check.startedAt ?? "",
      details: [],
      id: `check:${check.id}`,
      metrics,
      reason:
        check.state !== "completed"
          ? check.state === "failed"
            ? "This check did not finish, so it cannot tell us whether the model has improved."
            : "Checking how well the model handles examples it has not trained on."
          : baseline
            ? "This shows how the model performs before training. Later checks will show whether it improves."
            : pending
              ? "There are not enough matching checks to judge whether the model has improved."
              : `${summary.judgement} ${summary.explanation.replace("Training is in progress. ", "")} This assessment includes all checks up to step ${check.step.toLocaleString("en-US")}. The numbers below show the change since the previous check.`,
      state: check.state,
      title: `Step ${check.step.toLocaleString("en-US")}`,
    };
  });
}
