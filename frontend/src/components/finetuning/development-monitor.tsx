import { useQueries, useQuery } from "@tanstack/react-query";

import {
  DirectionalMetricSeriesChart,
  MultiSeriesChart,
} from "@/components/finetuning/finetuning-charts";
import { isTerminalStatus } from "@/components/finetuning/job-snapshot";
import { MonitorChartCard } from "@/components/finetuning/monitor-chart-card";
import { Alert } from "@/components/ui/alert";
import { errorMessage } from "@/lib/notify";
import type { TrainingCheck } from "@/openapi";
import {
  DECISION_METRICS,
  type DevelopmentMetric,
  developmentLossPoints,
  developmentPoints,
  fetchTrainingMonitoring,
  finite,
  GENERATION_METRICS,
  LOSS,
} from "./training-checks";

function MetricCard({
  checks,
  metric,
  modelName,
  loading,
}: {
  checks: TrainingCheck[];
  metric: DevelopmentMetric;
  modelName: string;
  loading: boolean;
}) {
  const points = developmentPoints(checks, metric);
  const latestCheck = [...checks]
    .filter(
      (check) =>
        check.state === "completed" &&
        check.stream === "development" &&
        metric.value(check.metrics ?? {}) != null
    )
    .sort((a, b) => a.step - b.step)
    .at(-1);
  const count = metric.count ? finite(latestCheck?.metrics?.[metric.count]) : null;
  const generation = latestCheck?.metrics?.generation as Record<string, unknown> | undefined;
  const scored =
    metric.id === "pass_rate" || metric.id === "accuracy" ? finite(generation?.scored) : null;
  const expected = scored != null ? finite(generation?.expected) : null;
  const scope =
    count != null
      ? `${count.toLocaleString()} decisions`
      : scored != null && expected != null
        ? `${scored.toLocaleString()} / ${expected.toLocaleString()} scored`
        : "development sample";
  const format = (value: number) =>
    metric.percent ? `${(value * 100).toFixed(1)}%` : value.toFixed(4);
  return (
    <MonitorChartCard
      emptyHint={`No ${metric.title.toLowerCase()} recorded`}
      help={metric.help}
      isLoading={loading}
      subtitle={`${scope} · per check`}
      title={metric.title}
    >
      {points.length ? (
        <DirectionalMetricSeriesChart
          better={metric.better}
          data={points}
          name={modelName}
          valueFormatter={format}
        />
      ) : null}
    </MonitorChartCard>
  );
}

export function DevelopmentMonitor({
  jobId,
  status,
  modelName,
  objective,
}: {
  jobId: string;
  status: string;
  modelName: string;
  color: string;
  objective?: string;
}) {
  const history = useQuery({
    queryFn: ({ signal }) => fetchTrainingMonitoring(jobId, signal),
    queryKey: ["training-validation-loss", jobId],
    refetchInterval: isTerminalStatus(status) ? false : 5_000,
  });
  const checks = history.data?.checks ?? [];
  const isDecision = objective === "decision_cross_entropy" || objective === "decision_supervised";
  const candidates = isDecision ? DECISION_METRICS : GENERATION_METRICS;
  const taskMetrics = candidates.filter((metric) =>
    checks.some((check) => developmentPoints([check], metric).length > 0)
  );
  const displayed = [
    ...taskMetrics,
    ...candidates.filter((metric) => !taskMetrics.includes(metric)),
  ].slice(0, 2);

  return (
    <>
      {displayed.map((metric) => (
        <MetricCard
          checks={checks}
          key={metric.id}
          loading={history.isPending}
          metric={metric}
          modelName={modelName}
        />
      ))}
      {history.error ? (
        <MonitorChartCard
          emptyHint="No development loss recorded"
          help={LOSS.help}
          title={LOSS.title}
        >
          <Alert variant="destructive">{errorMessage(history.error)}</Alert>
        </MonitorChartCard>
      ) : (
        <MetricCard
          checks={checks}
          loading={history.isPending}
          metric={LOSS}
          modelName={modelName}
        />
      )}
    </>
  );
}

export function DevelopmentMonitorSeries({
  runs,
}: {
  runs: Array<{ color: string; jobId: string; modelName: string; status: string }>;
}) {
  const histories = useQueries({
    queries: runs.map((run) => ({
      queryFn: ({ signal }: { signal?: AbortSignal }) => fetchTrainingMonitoring(run.jobId, signal),
      queryKey: ["training-validation-loss", run.jobId],
      refetchInterval: isTerminalStatus(run.status) ? false : 5_000,
    })),
  });
  const firstError = histories.find((history) => history.error)?.error;
  const isLoading = histories.some((history) => history.isPending);
  const series = runs.map((run, index) => ({
    color: run.color,
    id: run.jobId,
    name: run.modelName,
    points: developmentLossPoints(histories[index]?.data?.checks ?? []),
    terminal: isTerminalStatus(run.status),
  }));

  return (
    <MonitorChartCard
      emptyHint="No development loss recorded"
      help="Loss on the same held-out development sample as training progresses. Lower is better. Final benchmark results are reported separately."
      isLoading={isLoading}
      subtitle="fixed sample · one line per experiment"
      summary={
        firstError ? undefined : { kind: "loss", series, terminal: series.every((s) => s.terminal) }
      }
      title="Development loss"
    >
      {firstError ? (
        <Alert variant="destructive">{errorMessage(firstError)}</Alert>
      ) : series.some((item) => item.points.length > 0) ? (
        <MultiSeriesChart height={180} series={series} />
      ) : null}
    </MonitorChartCard>
  );
}
