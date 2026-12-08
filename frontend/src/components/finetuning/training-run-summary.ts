import type { MonitorEvent } from "@/components/research/monitor-data";
import type { TrainingCheck } from "@/openapi";
import { runTrend } from "./loss-chart";
import { DECISION_METRICS, developmentPoints, GENERATION_METRICS, LOSS } from "./training-checks";

export function trainingRunSummary(
  checks: TrainingCheck[],
  status: string,
  objective?: string,
  finalCheck?: TrainingCheck
): MonitorEvent & { outcome: string; explanation: string; judgement: string; trendLabel: string } {
  const decision = objective === "decision_cross_entropy" || objective === "decision_supervised";
  const candidates = [...(decision ? DECISION_METRICS : GENERATION_METRICS), LOSS];
  const attempt = Math.max(...checks.map((check) => check.attempt));
  const history = checks
    .filter((check) => check.attempt === attempt && check.stream === "development")
    .sort((a, b) => a.step - b.step);
  const measured = candidates.flatMap((metric) => {
    const generation = metric.id === "pass_rate" || metric.id === "accuracy";
    const relevant = history.filter((check) => metric.value(check.metrics ?? {}) != null);
    if (!relevant.length) return [];
    const points = developmentPoints(relevant, metric);
    if (!points.length) return [];
    const complete = (check: TrainingCheck) => {
      const coverage = generation
        ? (check.metrics?.generation as Record<string, unknown>)
        : check.coverage;
      return (
        check.state === "completed" &&
        Number(coverage?.expected) > 0 &&
        coverage?.scored === coverage?.expected
      );
    };
    const outcomeCheck = status === "succeeded" ? finalCheck : history.at(-1);
    const current =
      outcomeCheck && complete(outcomeCheck) ? metric.value(outcomeCheck.metrics ?? {}) : null;
    const baseline = relevant[0];
    const pair = outcomeCheck ? developmentPoints([baseline, outcomeCheck], metric) : [];
    const comparable =
      current != null &&
      baseline.step === 0 &&
      complete(baseline) &&
      outcomeCheck?.attempt === attempt &&
      (outcomeCheck === baseline || (pair.length === 2 && pair[1].comparableToPrevious));
    const delta = comparable
      ? Number(
          ((current - points[0].value) * (metric.better === "higher" ? 1 : -1)).toFixed(
            metric.percent ? 3 : 4
          )
        )
      : null;
    return [{ current, delta, metric, points, trend: runTrend(points, metric.better) }];
  });
  const improving = measured.filter(({ delta }) => delta != null && delta > 0);
  const worsening = measured.filter(({ delta }) => delta != null && delta < 0);
  const incomplete = !measured.length || measured.some(({ delta }) => delta == null);
  const label = incomplete
    ? "Insufficient evidence"
    : improving.length && worsening.length
      ? "Mixed performance"
      : worsening.length
        ? "Below starting performance"
        : improving.length
          ? "Above starting performance"
          : "No measured gain";
  const upward = measured.some(({ trend }) => trend?.direction === "improving");
  const downward = measured.some(({ trend }) => trend?.direction === "worsening");
  const trendLabel =
    !measured.length || measured.some(({ trend }) => !trend)
      ? "Assessing trend"
      : upward && downward
        ? "Mixed trends"
        : downward
          ? "Worsening"
          : upward
            ? worsening.length
              ? "Recovering"
              : "Improving"
            : "No clear trend";
  const outcome =
    status === "cancelled"
      ? "Training was cancelled."
      : status === "failed"
        ? "Training failed."
        : status === "succeeded"
          ? "Training finished."
          : status === "running"
            ? "Training is in progress."
            : "Training has not finished.";
  const taskImproved = improving.some(({ metric }) => metric.id !== LOSS.id);
  const judgement = incomplete
    ? "Not enough comparable evidence against the starting model."
    : improving.length && worsening.length
      ? "Performance is mixed against the starting model, not a clear overall improvement."
      : worsening.length
        ? "The model remains below its starting performance on development data."
        : taskImproved
          ? "The model performs better than the starting model on measured development tasks."
          : improving.length
            ? "Development fit is better than at the start; better task performance is unproven."
            : "Training has not produced a measured gain over the starting model.";
  const evidence =
    trendLabel === "Recovering"
      ? "Metrics are recovering across the run, but have not regained starting performance."
      : trendLabel === "Improving"
        ? "The run-wide trend is improving. Development results still need confirmation on a separate evaluation."
        : trendLabel === "Worsening"
          ? "The run-wide trend is worsening."
          : trendLabel === "Mixed trends"
            ? "The measured metrics are trending in different directions."
            : trendLabel === "Assessing trend"
              ? "At least five complete, comparable checkpoints are needed to judge the trend."
              : "There is no clear run-wide trend.";
  const explanation = `${outcome} ${evidence}`;
  return {
    actor: "Training monitor",
    assessment: {
      label,
      tone: incomplete
        ? "neutral"
        : worsening.length
          ? "warn"
          : improving.length
            ? "done"
            : "neutral",
    },
    at: "",
    comparisonLabel: "First",
    explanation,
    id: "training-run-summary",
    judgement,
    metrics: measured.map(({ metric, points, delta, current }) => {
      const format = (value: number) =>
        `${(value * (metric.percent ? 100 : 1)).toFixed(metric.percent ? 1 : 4)}${metric.percent ? "%" : ""}`;
      return {
        count: points.length,
        current: current == null ? "—" : format(current),
        id: metric.id,
        label: metric.title,
        previous: delta != null ? format(points[0].value) : undefined,
        range:
          delta != null
            ? ([
                Math.min(...points.map((point) => point.value)) * (metric.percent ? 100 : 1),
                Math.max(...points.map((point) => point.value)) * (metric.percent ? 100 : 1),
              ] as [number, number])
            : undefined,
        rangeLabel: "Observed checkpoint range",
        tone: delta == null || delta === 0 ? "neutral" : delta > 0 ? "success" : "error",
      };
    }),
    outcome,
    reason: `${judgement} ${explanation}`,
    title: "Run summary",
    trendLabel,
  };
}
