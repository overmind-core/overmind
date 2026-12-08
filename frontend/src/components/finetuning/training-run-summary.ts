import type { MonitorEvent } from "@/components/research/monitor-data";
import type { TrainingCheck } from "@/openapi";
import { runTrend } from "./loss-chart";
import {
  assessmentValue,
  DECISION_METRICS,
  developmentPoints,
  LOSS,
  STANDARD_METRICS,
} from "./training-checks";

export function trainingRunSummary(
  checks: TrainingCheck[],
  status: string,
  objective?: string,
  finalCheck?: TrainingCheck
): MonitorEvent & { outcome: string; explanation: string; judgement: string; trendLabel: string } {
  const decision = objective === "decision_cross_entropy" || objective === "decision_supervised";
  const candidates = [...(decision ? DECISION_METRICS : STANDARD_METRICS), LOSS];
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
          (
            (assessmentValue(metric, current) - assessmentValue(metric, points[0].value)) *
            (metric.better === "higher" ? 1 : -1)
          ).toFixed(metric.percent ? 3 : 4)
        )
      : null;
    return [
      {
        current,
        delta,
        metric,
        points,
        trend: runTrend(
          points.map((point) => ({ ...point, value: assessmentValue(metric, point.value) })),
          metric.better
        ),
      },
    ];
  });
  const improving = measured.filter(
    ({ delta, metric }) => delta != null && delta > 0 && metric.id !== "development_gap"
  );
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
  const upward = measured.some(
    ({ trend, metric }) => trend?.direction === "improving" && metric.id !== "development_gap"
  );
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
  const accuracyImproved = improving.some(({ metric }) =>
    ["hard_label_accuracy", "eval_mean_token_accuracy"].includes(metric.id)
  );
  const meanImproved = improving.some(({ metric }) => metric.id === "expected_score_mae");
  const gapWidened = worsening.some(({ metric }) => metric.id === "development_gap");
  const judgement = incomplete
    ? "There are not enough matching checks to tell whether training has improved the model."
    : improving.length && gapWidened
      ? `${accuracyImproved ? "Prediction accuracy has improved" : "Prediction error has fallen"}, but results on new examples are falling further behind training results. The model may be relying too much on the examples it trained on.`
      : improving.length && worsening.length
        ? "Training has improved some results and made others worse. There is no clear overall improvement yet."
        : worsening.length
          ? gapWidened
            ? "Results on new examples are falling further behind training results, without a measured improvement in prediction quality."
            : "The model is performing worse than before training on the examples used to check it."
          : accuracyImproved
            ? decision
              ? "The model makes more correct decisions than before training on the examples used to check it."
              : "The model predicts the next part of a response more accurately than before training. This does not yet tell us whether its complete answers are better."
            : improving.length
              ? decision
                ? meanImproved
                  ? "The model’s predicted scores are closer to the target scores than before training."
                  : "The model makes smaller prediction errors than before training on the examples used to check it."
                : "The model makes smaller prediction errors on examples it has not trained on. This does not yet tell us whether its complete answers are better."
              : "Training has not yet produced a clear improvement over the starting model.";
  const evidence =
    trendLabel === "Recovering"
      ? "Results are recovering after getting worse, but are still below where they started."
      : trendLabel === "Improving"
        ? "Results are improving across the run."
        : trendLabel === "Worsening"
          ? "Results are getting worse across the run."
          : trendLabel === "Mixed trends"
            ? "Some measures are improving while others are getting worse."
            : trendLabel === "Assessing trend"
              ? "More checks on the same examples are needed to see a reliable trend."
              : "Results do not show a clear direction across the run.";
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
        label: metric.summaryLabel,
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
