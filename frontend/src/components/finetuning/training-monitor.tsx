import { useMemo, useState } from "react";

import { type Query, useQueries, useQuery } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";

import apiClient from "@/client";
import { EntityRef } from "@/components/entity-ref";
import {
  DevelopmentMonitor,
  DevelopmentMonitorSeries,
} from "@/components/finetuning/development-monitor";
import {
  groupEvaluationDisplayRows,
  hasPendingEvaluations,
} from "@/components/finetuning/evaluation-plan";
import {
  ClassMetricsTable,
  ClassSeriesChart,
  ConfusionMatrixGrid,
  MetricSeriesChart,
  MultiSeriesChart,
} from "@/components/finetuning/finetuning-charts";
import {
  experimentColor,
  FtStatusBadge,
  METRIC_HELP,
  ProgressBar,
} from "@/components/finetuning/finetuning-chrome";
import {
  buildExperimentSnapshot,
  type ExperimentSnapshot,
  experimentLabel,
  isTerminalStatus,
  stepsLabelFor,
} from "@/components/finetuning/job-snapshot";
import { meanMetricScore } from "@/components/finetuning/judge-eval-score";
import {
  classMetricsSourceLabel,
  JudgeEvalTableRow,
  latestClassMetricsOf,
} from "@/components/finetuning/judge-eval-table";
import type { MetricPoint, MetricSeries } from "@/components/finetuning/loss-chart";
import type { MetricKind } from "@/components/finetuning/metric-summary";
import { ModelLiveAction } from "@/components/finetuning/model-live-action";
import { MonitorChartCard } from "@/components/finetuning/monitor-chart-card";
import { NativeEvaluationTable } from "@/components/finetuning/native-evaluation-table";
import { PredictionLabels } from "@/components/finetuning/prediction-labels";
import { RunConfiguration } from "@/components/finetuning/run-configuration";
import { scrubInfraLeak, userFacingJobError } from "@/components/finetuning/train/model-config";
import { TrainingExecutionLogView } from "@/components/finetuning/training-execution-log";
import { TrainingQuality } from "@/components/finetuning/training-quality";
import {
  replayExperimentSnapshot,
  TrainingReplayControls,
  useTrainingReplay,
} from "@/components/finetuning/training-replay";
import { getModelProviderInfo } from "@/components/model-provider";
import { ModelProviderChip } from "@/components/model-provider-chip";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { ButtonGroup } from "@/components/ui/button-group";
import { Card } from "@/components/ui/card";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { CountChip } from "@/components/ui/count-chip";
import { CreditsAmount } from "@/components/ui/credits";
import { DateTime } from "@/components/ui/datetime";
import { EmptyState } from "@/components/ui/empty-state";
import { Icon } from "@/components/ui/icons";
import { PageShell } from "@/components/ui/page-shell";
import { SortableHeader } from "@/components/ui/sortable-header";
import { LoadingState } from "@/components/ui/spinner";
import { StageBlocks } from "@/components/ui/stage-blocks";
import { Table, TableBody, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { TooltipProvider } from "@/components/ui/tooltip";
import {
  type LossCurveData,
  useCancelFinetuningJobMutation,
  useFinetuningJobQuery,
  useFinetuningRunJobsQuery,
  useProjectDatasetsQuery,
  useRetryFinetuningJobMutation,
} from "@/hooks/use-finetuning";
import { useDeployedModelsQuery } from "@/hooks/use-inference";
import { useTableSort } from "@/hooks/use-table-sort";
import { useTrainingSteps } from "@/hooks/use-training-steps";
import { ApiError } from "@/lib/api-error";
import { groupCostUsd, jobCostUsd } from "@/lib/finetuning-cost";
import {
  downloadStatusLine,
  progressPhaseLabel,
  stageDetailLine,
  stageLabel,
  stageStatusLine,
  trainingSetupMeasurement,
  trainingSetupStage,
} from "@/lib/finetuning-progress";
import { formatElapsed } from "@/lib/formatters";
import { errorMessage } from "@/lib/notify";
import { PROSE } from "@/lib/typography";
import { cn } from "@/lib/utils";
import type { FinetuningJobList, NativeEvaluation } from "@/openapi";
import { TrainingSupervision } from "./training-supervision";

export function WizardMonitor({
  projectId,
  groupId,
  jobId,
  onFocusJob,
  replay = false,
  onReplayChange,
}: {
  projectId: string;
  groupId: string;
  /** Focused experiment from the URL; null = "All". Derived, not latched, so the
   *  header jobs popover can switch experiments without remounting this route. */
  jobId?: string | null;
  onFocusJob: (jobId: string | null) => void;
  replay?: boolean;
  onReplayChange?: (replay: boolean) => void;
}) {
  const { data, isLoading, error } = useFinetuningRunJobsQuery(groupId);
  const jobs = data ?? [];

  const focusJob = jobs.length === 1 ? jobs[0] : (jobs.find((j) => j.id === jobId) ?? null);

  return (
    <TooltipProvider>
      <PageShell className="min-h-0" header={null} variant="full">
        {isLoading ? (
          <LoadingState fullPage label="Loading training run" />
        ) : error && jobs.length === 0 ? (
          <Alert variant="destructive">
            {errorMessage(error, "Couldn't load this training run.")}
          </Alert>
        ) : jobs.length > 0 ? (
          <div className="min-h-0 flex-1 space-y-5 overflow-auto scroll-fade-y">
            <TrainingMonitorPanel
              focusJobId={focusJob?.id ?? null}
              groupJobs={jobs}
              onFocusJob={onFocusJob}
              projectId={projectId}
              replay={replay}
            />
            {import.meta.env.DEV && onReplayChange && (
              <details className="pb-4 text-xs text-muted-foreground">
                <summary className="cursor-pointer">Developer tools</summary>
                <Button
                  className="mt-2"
                  onClick={() => onReplayChange(!replay)}
                  size="sm"
                  variant="secondary"
                >
                  {replay ? "Close replay" : "Dev replay"}
                </Button>
              </details>
            )}
          </div>
        ) : (
          <EmptyState
            action={
              <Button asChild size="sm" variant="secondary">
                <Link to="/training">Back to training</Link>
              </Button>
            }
            className="flex-1"
            description="This training run doesn't exist, or its jobs were removed."
            icon={Icon.training}
            size="section"
            title="No jobs found"
          />
        )}
      </PageShell>
    </TooltipProvider>
  );
}

export function TrainingMonitorPanel({
  focusJobId,
  projectId,
  groupJobs,
  onFocusJob,
  replay = false,
}: {
  focusJobId: string | null;
  projectId: string;
  groupJobs: FinetuningJobList[];
  onFocusJob: (jobId: string | null) => void;
  replay?: boolean;
}) {
  const multi = groupJobs.length > 1;
  const anchorJobId = focusJobId ?? groupJobs[0]?.id;
  const jobQuery = useFinetuningJobQuery(anchorJobId);
  const job = jobQuery.data;
  const replayState = useTrainingReplay(job, replay);
  const datasetsQuery = useProjectDatasetsQuery(projectId);
  // Scoped to the run's capability (its experiments share one): a project-wide page
  // hid any deployment outside the project's newest rows.
  const deployedQuery = useDeployedModelsQuery({
    capability: groupJobs[0]?.capability ?? undefined,
    pageSize: 100,
    projectId,
  });
  const experimentId = groupJobs.some(isNativeJob) ? groupJobs[0]?.groupId : null;
  const experimentQuery = useQuery({
    enabled: !!experimentId,
    queryFn: async () => {
      try {
        return await apiClient.trainingExperiments.trainingExperimentsRetrieve({
          id: experimentId!,
        });
      } catch (error) {
        // Ad-hoc job groups do not have a TrainingExperiment record.
        if (error instanceof ApiError && error.status === 404) return null;
        throw error;
      }
    },
    queryKey: ["training-experiment", projectId, experimentId],
    refetchInterval: (query) =>
      query.state.data === null ||
      ["completed", "failed", "cancelled"].includes(query.state.data?.state ?? "")
        ? false
        : 5_000,
  });
  const experimentEvaluationId = experimentQuery.data?.evaluation;
  const experimentEvaluationQuery = useQuery({
    enabled: !!experimentEvaluationId,
    queryFn: () =>
      apiClient.nativeEvaluations.nativeEvaluationsRetrieve({ id: experimentEvaluationId! }),
    queryKey: ["native-evaluation", projectId, experimentEvaluationId],
    refetchInterval: (query) => {
      const state = query.state.data?.state;
      return query.state.data?.deletedAt ||
        ["completed", "failed", "submission_unknown"].includes(state ?? "")
        ? false
        : 5_000;
    },
  });
  const deployedUuidByServingId = useMemo(() => {
    const map = new Map<string, string>();
    for (const m of deployedQuery.data?.results ?? []) {
      if (m.modelId) map.set(m.modelId, m.id);
    }
    return map;
  }, [deployedQuery.data]);

  const curvesQueries = useQueries({
    queries: groupJobs.map((j) => ({
      queryFn: async () =>
        (await apiClient.finetuningJobs.finetuningJobsLossCurvesRetrieve({
          id: j.id,
        })) as unknown as LossCurveData,
      queryKey: ["finetuning-loss-curves", j.id] as const,
      refetchInterval: (query: Query<LossCurveData>) =>
        !isTerminalStatus(j.status as string) ||
        hasPendingEvaluations(
          j,
          query.state.data?.judge_evals ?? (j.progress as LossCurveData | null)?.judge_evals ?? []
        )
          ? 3_000
          : false,
      refetchIntervalInBackground: true,
    })),
  });

  const { sort, onSort, sortRows } = useTableSort<
    "experiment" | "evaluation" | "status" | "score" | "model" | "samples" | "created"
  >();
  if (jobQuery.error && !job) {
    return (
      <Alert variant="destructive">
        {errorMessage(jobQuery.error, "Couldn't load this job. It may have been deleted.")}
      </Alert>
    );
  }
  if (!job) return <LoadingState label="Loading training job" />;

  const replaySource = groupJobs.find((row) => row.id === job.id) ?? groupJobs[0];
  const replaySnapshot =
    replay && replaySource && replayState.events.length > 0
      ? replayExperimentSnapshot(
          replaySource,
          replayState.events,
          replayState.current,
          experimentColor(groupJobs.indexOf(replaySource))
        )
      : null;
  const snapshots = groupJobs.map((j, i) =>
    replaySnapshot?.job.id === j.id
      ? replaySnapshot
      : buildExperimentSnapshot(j, curvesQueries[i]?.data, experimentColor(i))
  );
  const focus = replaySnapshot
    ? replaySnapshot
    : focusJobId
      ? (snapshots.find((s) => s.job.id === focusJobId) ?? snapshots[0])
      : multi
        ? null
        : snapshots[0];
  const isAll = focus == null;

  const metricsLoading = replay
    ? false
    : isAll
      ? curvesQueries.some((q) => q.isLoading)
      : (curvesQueries[snapshots.indexOf(focus)]?.isLoading ?? false);

  const judgeEvalRows = groupEvaluationDisplayRows(focus ? [focus] : snapshots);
  const nativePlans = new Map<string, NativeEvaluation>();
  for (const snapshot of snapshots) {
    const plan = snapshot.job.nativeEvaluation;
    if (plan) nativePlans.set(plan.id, plan);
  }
  if (job.nativeEvaluation) nativePlans.set(job.nativeEvaluation.id, job.nativeEvaluation);
  if (experimentEvaluationQuery.data) {
    nativePlans.set(experimentEvaluationQuery.data.id, experimentEvaluationQuery.data);
  }

  // The backend stamps class_metrics only for label-referenced eval datasets.
  const hasClassMetrics = snapshots.some((s) =>
    s.judgeEvals.some((e) => e.class_metrics?.classes?.length)
  );
  const focusClassMetrics = focus ? latestClassMetricsOf(focus.judgeEvals) : null;
  const classRowsForFocus = focus
    ? focus.judgeEvals.filter((e) => e.class_metrics?.classes?.length)
    : [];

  const seriesOf = (pick: (s: ExperimentSnapshot) => MetricPoint[]): MetricSeries[] =>
    snapshots.map((s) => ({
      color: s.color,
      id: s.job.id,
      name:
        getModelProviderInfo(s.job.baseModel).modelLabel +
        (snapshots.filter((other) => other.job.baseModel === s.job.baseModel).length > 1
          ? ` · ${experimentLabel(s.job)}`
          : ""),
      points: pick(s),
      terminal: s.terminal,
    }));
  const trainLossPointsOf = (s: ExperimentSnapshot): MetricPoint[] =>
    s.trainPoints
      .filter((p) => p.train != null)
      .map((p) => ({ step: p.step, value: p.train as number }));
  const lossSeries = seriesOf(trainLossPointsOf);
  const hasPoints = (series: MetricSeries[]) => series.some((s) => s.points.length > 0);
  const summaryFor = (kind: MetricKind, series: MetricSeries[]) => ({
    kind,
    series: focus ? series.filter((item) => item.id === focus.job.id) : series,
    terminal: focus?.terminal ?? snapshots.every((snapshot) => snapshot.terminal),
  });

  const datasetName =
    datasetsQuery.data?.results?.find((d) => d.id === job.dataset)?.name ??
    (job.dataset ? `${job.dataset.slice(0, 8)}…` : "—");

  return (
    <div className="flex flex-col gap-5 pb-6">
      {replay && <TrainingReplayControls {...replayState} />}
      {multi && (
        <div className="flex flex-wrap items-start justify-between gap-x-6 gap-y-3">
          <div className="flex min-w-0 flex-col gap-2">
            <h3 className="inline-flex items-center gap-1.5 text-xs text-foreground">
              Experiments
              <CountChip count={groupJobs.length} />
            </h3>
            <div
              aria-label="Experiments"
              className="flex flex-wrap items-center gap-1.5"
              role="group"
            >
              <button
                aria-pressed={isAll}
                className={cn(EXPERIMENT_CHIP_CLASS, isAll && EXPERIMENT_CHIP_SELECTED_CLASS)}
                onClick={() => onFocusJob(null)}
                type="button"
              >
                All
              </button>
              {snapshots.map((s) => (
                <ExperimentChip
                  key={s.job.id}
                  onSelect={() => onFocusJob(s.job.id)}
                  selected={focus?.job.id === s.job.id}
                  snapshot={s}
                />
              ))}
            </div>
          </div>
          <dl className="flex max-w-full shrink-0 flex-col items-end gap-1 text-xs">
            <div className="flex items-baseline gap-2">
              <dt className="text-muted-foreground">Dataset</dt>
              <dd className="max-w-[240px]">
                <EntityRef
                  className="text-xs"
                  id={job.dataset}
                  kind="dataset"
                  name={datasetName}
                  projectId={projectId}
                />
              </dd>
            </div>
            <PredictionLabels
              datasetNames={
                new Map(datasetsQuery.data?.results?.map((dataset) => [dataset.id, dataset.name]))
              }
              jobs={(focus ? [focus.job] : groupJobs).filter(isNativeJob)}
            />
            <div className="flex items-baseline gap-2">
              <dt className="text-muted-foreground">Started</dt>
              <dd className="font-medium">
                <DateTime value={job.startedAt ?? job.createdAt} />
              </dd>
            </div>
            {!replay && (
              <div className="flex items-baseline gap-2">
                <dt className="text-muted-foreground">Credits used</dt>
                <dd className="font-mono font-medium tabular-nums">
                  {(() => {
                    const c = groupCostUsd(groupJobs);
                    return c != null ? <CreditsAmount usd={c} /> : "—";
                  })()}
                </dd>
              </div>
            )}
            {!replay && job.completedAt && focus && (
              <div className="flex items-baseline gap-2">
                <dt className="text-muted-foreground">Ended</dt>
                <dd className="font-medium">
                  <DateTime value={job.completedAt} />
                </dd>
              </div>
            )}
          </dl>
        </div>
      )}

      {isAll ? (
        <div className="flex flex-col gap-3">
          {snapshots.map((s) => (
            <ExperimentRunCard
              key={s.job.id}
              projectId={projectId}
              replaying={replay && s.job.id === replaySnapshot?.job.id}
              snapshot={s}
            />
          ))}
        </div>
      ) : (
        <div className={cn("grid items-stretch gap-4", !replay && "xl:grid-cols-3")}>
          <div className={!replay ? "min-w-0 xl:col-span-2" : "min-w-0"}>
            <ExperimentRunCard
              datasetName={multi ? undefined : datasetName}
              projectId={projectId}
              replaying={replay}
              showIdentityMeta={!multi}
              snapshot={focus}
            />
          </div>
          {!replay && (
            <TrainingQuality
              jobId={focus.job.id}
              key={focus.job.id}
              objective={focus.job.trainingContract?.objective}
              status={focus.job.status}
              terminal={focus.terminal}
            />
          )}
        </div>
      )}
      {focus && !replay && (
        <TrainingSupervision
          jobId={focus.job.id}
          key={focus.job.id}
          objective={focus.job.trainingContract?.objective}
          status={focus.job.status}
          terminal={focus.terminal}
        />
      )}

      <div>
        <div className="flex min-w-0 flex-col gap-2">
          <div className="grid gap-4 md:grid-cols-2">
            <MonitorChartCard
              emptyHint="No train loss from provider yet"
              help={METRIC_HELP.loss}
              isLoading={metricsLoading}
              subtitle={isAll ? "train · one line per experiment" : "train loss · per step"}
              summary={isAll ? summaryFor("loss", lossSeries) : undefined}
              title="Loss"
            >
              {isAll ? (
                hasPoints(lossSeries) ? (
                  <MultiSeriesChart height={180} series={lossSeries} />
                ) : null
              ) : trainLossPointsOf(focus).length > 0 ? (
                <MetricSeriesChart
                  better="lower"
                  data={trainLossPointsOf(focus)}
                  height={180}
                  name={getModelProviderInfo(focus.job.baseModel).modelLabel}
                />
              ) : null}
            </MonitorChartCard>

            {focus && !replay && (
              <DevelopmentMonitor
                color={focus.color}
                jobId={focus.job.id}
                key={focus.job.id}
                modelName={getModelProviderInfo(focus.job.baseModel).modelLabel}
                objective={focus.job.trainingContract?.objective}
                status={focus.job.status}
              />
            )}

            {isAll && !replay && (
              <DevelopmentMonitorSeries
                runs={snapshots.map((s) => ({
                  color: s.color,
                  jobId: s.job.id,
                  modelName:
                    getModelProviderInfo(s.job.baseModel).modelLabel +
                    (snapshots.filter((other) => other.job.baseModel === s.job.baseModel).length > 1
                      ? ` · ${experimentLabel(s.job)}`
                      : ""),
                  status: s.job.status,
                }))}
              />
            )}

            {hasClassMetrics && (
              <MonitorChartCard
                emptyHint={
                  isAll
                    ? "Select an experiment above to view class metrics"
                    : "Per-class metrics appear once a checkpoint eval finishes on a labelled dataset"
                }
                help={METRIC_HELP.classTable}
                isLoading={metricsLoading}
                subtitle={
                  focusClassMetrics ? classMetricsSourceLabel(focusClassMetrics.row) : undefined
                }
                title="Class metrics"
              >
                {focusClassMetrics ? (
                  <div className="[&_td:first-child]:pl-3 [&_td:last-child]:pr-3 [&_th:first-child]:pl-3 [&_th:last-child]:pr-3">
                    <ClassMetricsTable metrics={focusClassMetrics.metrics} />
                  </div>
                ) : null}
              </MonitorChartCard>
            )}

            {hasClassMetrics && (
              <MonitorChartCard
                emptyHint={
                  isAll
                    ? "Select an experiment above to view the confusion matrix"
                    : "The confusion matrix appears once a checkpoint eval finishes on a labelled dataset"
                }
                help={METRIC_HELP.confusion}
                isLoading={metricsLoading}
                subtitle={
                  focusClassMetrics ? classMetricsSourceLabel(focusClassMetrics.row) : undefined
                }
                title="Confusion matrix"
              >
                {focusClassMetrics?.metrics.confusion_matrix?.labels?.length ? (
                  <ConfusionMatrixGrid data={focusClassMetrics.metrics.confusion_matrix} />
                ) : null}
              </MonitorChartCard>
            )}

            {hasClassMetrics && (
              <MonitorChartCard
                className="md:col-span-2"
                emptyHint={
                  isAll
                    ? "Select an experiment above to view per-class trends"
                    : "Per-class trends appear once two or more evals finish on a labelled dataset"
                }
                help={METRIC_HELP.classSeries}
                isLoading={metricsLoading}
                subtitle="per class · across checkpoint evals"
                title="Precision / recall over checkpoints"
              >
                {classRowsForFocus.length > 0 ? (
                  <ClassSeriesChart rows={classRowsForFocus} />
                ) : null}
              </MonitorChartCard>
            )}
          </div>
        </div>
      </div>

      {/* Focus mode only: per-experiment configs differ in All mode. */}
      {focus && (
        <RunConfiguration
          datasetNames={
            new Map(datasetsQuery.data?.results?.map((dataset) => [dataset.id, dataset.name]))
          }
          job={job}
          projectId={projectId}
        />
      )}
      {!replay && snapshots.some((s) => isNativeJob(s.job)) && (
        <NativeEvaluationTable
          error={experimentQuery.error ?? experimentEvaluationQuery.error}
          focusJobId={focusJobId}
          jobs={groupJobs}
          loading={experimentQuery.isLoading || experimentEvaluationQuery.isLoading}
          plans={[...nativePlans.values()]}
          projectId={projectId}
        />
      )}
      {!replay &&
        !(focus ? isNativeJob(focus.job) : snapshots.every((s) => isNativeJob(s.job))) && (
          <Card className="flex flex-col gap-3 overflow-hidden p-4 pb-0">
            <div className="flex items-center gap-2">
              <Icon.successDouble className="size-4 text-muted-foreground" />
              <h3 className="text-xs">Evals</h3>
              <CountChip className="ml-auto" count={judgeEvalRows.length} />
            </div>
            {judgeEvalRows.length === 0 ? (
              <p className={cn(PROSE, "pb-4 text-sm text-muted-foreground")}>
                {job.evalDataset && job.evalSet
                  ? "No evaluations selected."
                  : "No eval dataset or eval set linked. Judge scores stay empty."}
              </p>
            ) : (
              // No outer overflow-x-auto: Table already scrolls; a second nested
              // scroller fights it. -mx-4 cancels the Card padding so the separators
              // reach the card edges.
              <div className="-mx-4">
                {/* min-w-0 overrides Table's min-w-max; Model is the only column
                without a width, so it absorbs the leftover card width. */}
                <Table className="w-full min-w-0 table-fixed">
                  <TableHeader className="border-t border-border">
                    <TableRow>
                      {/* border-r-0: merge with the next header so the chevron
                      gutter doesn't read as an empty column. */}
                      <TableHead aria-label="Expand" className="w-10 border-r-0 px-1" />
                      {isAll && (
                        <SortableHeader
                          className="w-48 whitespace-nowrap px-2"
                          label="Experiment"
                          onSort={onSort}
                          sort={sort}
                          sortKey="experiment"
                        />
                      )}
                      <SortableHeader
                        className="w-56 whitespace-nowrap px-2"
                        label="Evaluation"
                        onSort={onSort}
                        sort={sort}
                        sortKey="evaluation"
                      />
                      <SortableHeader
                        className="w-44 whitespace-nowrap px-2"
                        label="Status"
                        onSort={onSort}
                        sort={sort}
                        sortKey="status"
                      />
                      <SortableHeader
                        className="w-36 whitespace-nowrap px-2"
                        label="Score"
                        onSort={onSort}
                        sort={sort}
                        sortKey="score"
                      />
                      <SortableHeader
                        className="px-2"
                        label="Model"
                        onSort={onSort}
                        sort={sort}
                        sortKey="model"
                      />
                      <SortableHeader
                        className="w-20 whitespace-nowrap px-2 text-center"
                        label="Samples"
                        onSort={onSort}
                        sort={sort}
                        sortKey="samples"
                      />
                      <SortableHeader
                        className="w-28 whitespace-nowrap px-2"
                        label="Created"
                        onSort={onSort}
                        sort={sort}
                        sortKey="created"
                      />
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {sortRows(judgeEvalRows, ({ row, snapshots: rowSnapshots }, key) => {
                      if (key === "experiment")
                        return rowSnapshots.map((s) => s.job.name).join(", ");
                      if (key === "evaluation") return row.checkpoint_step ?? row.kind;
                      if (key === "status") return row.status;
                      if (key === "score") return meanMetricScore(row);
                      if (key === "model") return row.model_id;
                      if (key === "samples") return row.sample_count;
                      return row.created_at ? new Date(row.created_at).getTime() : null;
                    }).map(({ row, snapshots: rowSnapshots }) => (
                      <JudgeEvalTableRow
                        deployedUuidByServingId={deployedUuidByServingId}
                        isAll={isAll}
                        key={`${row.kind}-${row.eval_run_id ?? `${rowSnapshots[0].job.id}-${row.id}`}`}
                        projectId={projectId}
                        row={row}
                        snapshots={rowSnapshots}
                      />
                    ))}
                  </TableBody>
                </Table>
              </div>
            )}
          </Card>
        )}
    </div>
  );
}

function ExperimentRunCard({
  snapshot,
  projectId,
  datasetName,
  showIdentityMeta = false,
  replaying = false,
}: {
  snapshot: ExperimentSnapshot;
  projectId: string;
  datasetName?: string;
  showIdentityMeta?: boolean;
  replaying?: boolean;
}) {
  const job = snapshot.job;
  const liveStep = useTrainingSteps(job.id, !replaying && job.status === "running");
  const currentStep = snapshot.progress.trained_steps;
  const hasNewStep = liveStep != null && (currentStep == null || liveStep.step > currentStep);
  const progress = hasNewStep
    ? { ...snapshot.progress, total_steps: liveStep.total, trained_steps: liveStep.step }
    : snapshot.progress;
  const percent = hasNewStep ? (100 * liveStep.step) / liveStep.total : snapshot.percent;
  const displaySnapshot = hasNewStep
    ? {
        ...snapshot,
        liveProgress: {
          ...snapshot.liveProgress,
          diagnostics: {
            ...snapshot.liveProgress?.diagnostics,
            completed: liveStep.step,
            stage: "training",
            total: liveStep.total,
            unit: "steps",
          },
          phase: "training",
          stage: "training",
        },
        percent,
        progress,
      }
    : snapshot;
  const terminal = snapshot.terminal;
  const stepsLabel = stepsLabelFor(progress);
  const percentLabel =
    percent != null ? `${percent.toFixed(0)}%` : job.status === "succeeded" ? "100%" : "—";
  const timeLabel = replaying ? null : experimentTimeLabel(snapshot);
  const native = isNativeJob(job);
  const setupStage = trainingSetupStage(displaySnapshot.liveProgress, job.status);

  return (
    <Card className="flex h-full flex-col p-4">
      <div className="flex flex-col justify-between gap-4 pb-4 sm:flex-row">
        <div className="flex min-w-0 flex-col items-start gap-3">
          <h3 className="text-sm font-medium text-foreground">{experimentLabel(job)}</h3>
          <ModelProviderChip className="max-w-[260px]" model={job.baseModel} />
        </div>
        <dl className="flex shrink-0 flex-col items-start gap-2 text-xs sm:items-end">
          {showIdentityMeta && datasetName != null && (
            <div className="flex items-baseline gap-2">
              <dt className="text-muted-foreground">Dataset</dt>
              <dd className="max-w-[240px]">
                <EntityRef
                  className="text-xs"
                  id={job.dataset}
                  kind="dataset"
                  name={datasetName}
                  projectId={projectId}
                />
              </dd>
            </div>
          )}
          {showIdentityMeta && native && <PredictionLabels jobs={[job]} />}
          {showIdentityMeta && (
            <div className="flex items-baseline gap-2">
              <dt className="text-muted-foreground">Started</dt>
              <dd className="font-medium">
                <DateTime value={job.startedAt ?? job.createdAt} />
              </dd>
            </div>
          )}
          {!replaying && (
            <div className="flex items-baseline gap-2">
              <dt className="text-muted-foreground">Credits used</dt>
              <dd className="font-mono font-medium tabular-nums">
                {(() => {
                  const c = jobCostUsd(job);
                  return c != null ? <CreditsAmount usd={c} /> : "—";
                })()}
              </dd>
            </div>
          )}
          {!replaying && job.completedAt && (
            <div className="flex items-baseline gap-2">
              <dt className="text-muted-foreground">Ended</dt>
              <dd className="font-medium">
                <DateTime value={job.completedAt} />
              </dd>
            </div>
          )}
        </dl>
      </div>

      {!setupStage && (
        <div className="-mx-4 flex flex-1 flex-col justify-center gap-4 border-t border-border/70 px-4 py-6">
          <div className="flex flex-wrap items-baseline justify-between gap-x-4 gap-y-1">
            <div className="flex items-baseline gap-2.5">
              <span className="font-mono text-3xl font-normal leading-none tabular-nums">
                {percentLabel}
              </span>
              <span className="text-xs tabular-nums text-muted-foreground">
                {stepsLabel !== "—"
                  ? `Step ${stepsLabel}`
                  : terminal
                    ? "Done"
                    : progressPhaseLabel(snapshot.liveProgress, job.status)}
              </span>
            </div>
            {timeLabel && (
              <span className="text-xs tabular-nums text-muted-foreground">{timeLabel}</span>
            )}
          </div>
          {(!terminal || percent != null || job.status === "succeeded") && (
            <ProgressBar
              label="Training progress"
              percent={job.status === "succeeded" ? 100 : percent}
              terminal={job.status === "succeeded"}
            />
          )}
        </div>
      )}

      <RunActivity projectId={projectId} replaying={replaying} snapshot={displaySnapshot} />
    </Card>
  );
}

function experimentTimeLabel(s: ExperimentSnapshot): string | null {
  const elapsed = s.progress.elapsed_seconds;
  const range = s.progress.eta_range_seconds;
  const remaining =
    Array.isArray(range) &&
    range.length === 2 &&
    range.every((value) => Number.isFinite(value) && value >= 0) &&
    range[1] >= range[0] &&
    range[1] > 0
      ? `${Math.floor(range[0] / 60)}–${Math.ceil(range[1] / 60)} min training remaining (estimate)`
      : null;
  if (s.terminal) {
    return elapsed != null ? `${formatElapsed(elapsed)} total` : null;
  }
  return (
    [elapsed != null && elapsed > 0 ? `${formatElapsed(elapsed)} elapsed` : null, remaining]
      .filter(Boolean)
      .join(" · ") || null
  );
}

function experimentStatusLine(s: ExperimentSnapshot): string {
  const progress = s.liveProgress;
  const activity = progress?.activity ?? [];
  const status = s.job.status as string;
  const phase = progress?.phase || status;
  const isDeploying = status === "deploying";
  const isTraining =
    !isDeploying && !s.terminal && phase === "training" && s.progress.trained_steps != null;
  const downloadLine = downloadStatusLine(progress);
  if (s.terminal) {
    // A failed job's persisted reason beats the last provider log line — jobs
    // that die before emitting activity otherwise show a bare "Failed" chip.
    if (status === "failed" && s.job.errorMessage?.trim()) {
      return userFacingJobError(s.job.errorMessage);
    }
    const last = activity.at(-1);
    return last?.kind === "stage" ? "" : (last?.message ?? "");
  }
  if (status === "awaiting_launch") return "Data ready · training has not started";
  if (downloadLine) return downloadLine;
  const stageLine = stageStatusLine(progress);
  if (stageLine) return stageLine;
  if (isTraining) {
    const { trained_steps, total_steps } = s.progress;
    return `Training — step ${trained_steps}${total_steps != null ? ` / ${total_steps}` : ""}`;
  }
  const label = isDeploying ? "Deploying" : progressPhaseLabel(progress, status);
  const latest = activity.at(-1)?.message;
  if (latest) return `${label} — ${scrubInfraLeak(latest)}`;
  if (
    ["preprocessing", "preparing", "submission_unknown", "queued", "validating_files"].includes(
      status
    )
  ) {
    return label;
  }
  return `${label} · provider stage not reported`;
}

function RunActivity({
  snapshot,
  projectId,
  replaying = false,
}: {
  snapshot: ExperimentSnapshot;
  projectId: string;
  replaying?: boolean;
}) {
  const [expanded, setExpanded] = useState(replaying);
  const cancelMutation = useCancelFinetuningJobMutation(projectId);
  const retryMutation = useRetryFinetuningJobMutation(projectId);

  const activity = snapshot.liveProgress?.activity ?? [];
  const status = snapshot.job.status as string;
  const statusLine = experimentStatusLine(snapshot);
  const activeStageLabel = snapshot.terminal ? null : stageLabel(snapshot.liveProgress);
  const setupStage = trainingSetupStage(snapshot.liveProgress, status);
  const setupMeasurement = setupStage ? trainingSetupMeasurement(snapshot.liveProgress) : null;
  const countLine = setupMeasurement
    ? `${activeStageLabel ?? "Preparing"} · ${setupMeasurement.text}`
    : null;
  const activityLines =
    countLine && !activity.at(-1)?.message.includes(setupMeasurement?.text ?? "")
      ? [...activity, { kind: "progress", message: countLine }]
      : activity;
  const inlineDetail = setupStage
    ? null
    : snapshot.terminal
      ? null
      : (stageDetailLine(snapshot.liveProgress) ?? statusLine);
  const deployedModelId = snapshot.job.deployedModelId;
  const activityButton = (
    <Button
      aria-expanded={expanded}
      aria-label={expanded ? "Hide activity log" : "Show activity log"}
      onClick={() => setExpanded((value) => !value)}
      size="sm"
      variant="secondary"
    >
      Execution log
      <Icon.chevronDown className={cn("size-3 transition-transform", expanded && "rotate-180")} />
    </Button>
  );

  return (
    <div className="-mx-4 flex flex-col gap-1.5 border-t border-border/70 px-4 pt-3">
      <div
        className={cn("flex flex-wrap items-center gap-x-2.5 gap-y-2", setupMeasurement && "pb-5")}
      >
        <div
          className={cn(
            "flex min-w-0 items-center gap-2.5",
            setupStage ? "min-w-[18rem] flex-1" : "shrink-0"
          )}
        >
          {setupStage ? (
            <ButtonGroup
              aria-label="Training setup stage"
              className="h-7 shrink-0 overflow-hidden border-foreground bg-foreground"
            >
              <FtStatusBadge
                className="h-full shrink-0 rounded-none border-0 font-normal"
                fallback="queued"
                label={activeStageLabel ?? undefined}
                solidProgress
                spinnerOnly
                status={status}
                taskId={snapshot.job.id}
              />
              <span className="inline-flex items-center border-l border-background/20 px-2 font-mono text-xs tabular-nums text-background">
                {setupStage.current}/{setupStage.total}
              </span>
            </ButtonGroup>
          ) : (
            <FtStatusBadge
              className="shrink-0 font-normal"
              fallback="queued"
              label={activeStageLabel ?? undefined}
              solidProgress
              spinnerOnly
              status={status}
              taskId={snapshot.job.id}
            />
          )}
          {setupStage && (
            <div className="relative min-w-28 flex-1">
              <StageBlocks
                active
                current={setupStage.current}
                fraction={setupStage.fraction}
                label="Training setup stages"
                total={setupStage.total}
              />
              {setupMeasurement && (
                <span className="absolute right-0 top-full font-mono text-xs tabular-nums text-muted-foreground">
                  {setupMeasurement.text}
                </span>
              )}
            </div>
          )}
        </div>
        {inlineDetail && (
          <p
            className="min-w-0 flex-1 font-mono text-xs leading-7 tabular-nums text-muted-foreground"
            title={statusLine}
          >
            {inlineDetail}
          </p>
        )}
        {replaying ? (
          activityButton
        ) : (
          <ModelLiveAction
            capabilityId={snapshot.job.capability}
            jobs={[snapshot.job]}
            projectId={projectId}
          >
            {status === "succeeded" && deployedModelId && (
              <Button asChild size="sm">
                <Link
                  params={{ modelId: deployedModelId }}
                  search={{ projectId }}
                  to="/inference/$modelId"
                >
                  <Icon.inference className="size-3.5" />
                  Inference
                </Link>
              </Button>
            )}
            {(status === "failed" || status === "cancelled") && (
              <Button
                disabled={retryMutation.isPending}
                onClick={() => retryMutation.mutate(snapshot.job.id)}
                size="sm"
                variant="secondary"
              >
                <Icon.refresh />
                Retry
              </Button>
            )}
            {!snapshot.terminal && (
              <ConfirmDialog
                cancelLabel="Keep running"
                confirmLabel="Cancel Job"
                description="Requests cancellation. Completed checks and saved checkpoints remain available."
                destructive
                isPending={cancelMutation.isPending}
                onConfirm={() => cancelMutation.mutate(snapshot.job.id)}
                title="Cancel this job?"
                trigger={
                  <Button size="sm" variant="secondary">
                    Cancel
                  </Button>
                }
              />
            )}
            {activityButton}
          </ModelLiveAction>
        )}
      </div>
      <TrainingExecutionLogView
        key={snapshot.job.id}
        open={expanded}
        output={activityLines.map((line) => scrubInfraLeak(line.message ?? "")).join("\n")}
        replaying={replaying}
        snapshot={snapshot}
      />
    </div>
  );
}

const EXPERIMENT_CHIP_CLASS =
  "inline-flex h-7 max-w-full items-center gap-1.5 whitespace-nowrap rounded-md border border-border px-2 text-xs font-medium text-muted-foreground transition-colors hover:border-border hover:bg-wash-raised hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring";
const EXPERIMENT_CHIP_SELECTED_CLASS = "border-primary/50 bg-primary/5 text-foreground";

function ExperimentChip({
  snapshot,
  selected,
  onSelect,
}: {
  snapshot: ExperimentSnapshot;
  selected: boolean;
  onSelect: () => void;
}) {
  const { job, progress } = snapshot;
  const stepLabel =
    !snapshot.terminal && progress.trained_steps != null
      ? `${progress.trained_steps}/${progress.total_steps ?? "—"}`
      : null;
  return (
    <button
      aria-pressed={selected}
      className={cn(EXPERIMENT_CHIP_CLASS, selected && EXPERIMENT_CHIP_SELECTED_CLASS)}
      onClick={onSelect}
      title={job.name || job.baseModel}
      type="button"
    >
      <ModelProviderChip
        className="h-auto border-0 bg-transparent p-0"
        compact
        model={job.baseModel}
      />
      {stepLabel && (
        <span className="font-mono text-xs tabular-nums text-muted-foreground">{stepLabel}</span>
      )}
    </button>
  );
}

function isNativeJob(job: FinetuningJobList): boolean {
  return ["decision_cross_entropy", "decision_supervised"].includes(
    String((job.trainingContract as Record<string, unknown> | undefined)?.objective)
  );
}
