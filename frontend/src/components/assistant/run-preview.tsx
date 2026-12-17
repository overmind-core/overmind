import { asRunSummary, ScoreChip } from "@/components/evaluations/run-comparison";
import { userFacingJobError } from "@/components/finetuning/train/model-config";
import { ModelOptionLabel } from "@/components/model-option-label";
import { Spinner } from "@/components/ui/spinner";
import { isActiveRunStatus, useEvalRunGroupQuery, useEvalRunQuery } from "@/hooks/use-evaluations";
import { type FinetuningJudgeEvalRow, useFinetuningRunJobsQuery } from "@/hooks/use-finetuning";
import { parseFinetuningProgress, stageLabel } from "@/lib/finetuning-progress";
import { StatusBadge } from "@/lib/job-status";
import { isTerminalFinetuningStatus } from "@/lib/running-jobs";
import type { EvalRun, EvalRunDetail, FinetuningJobList } from "@/openapi";

function ResultLine({
  model,
  status,
  baseline,
  detail,
  error,
  children,
}: {
  model: string;
  status: string;
  baseline?: boolean;
  detail?: string;
  error?: string;
  children?: React.ReactNode;
}) {
  return (
    <div className="space-y-1.5 border-t border-border/70 pt-2">
      <div className="flex min-w-0 items-center gap-2">
        {model ? <ModelOptionLabel model={model} /> : <span className="flex-1" />}
        {baseline && <span className="text-muted-foreground">Baseline</span>}
        <StatusBadge fallback="unknown" status={status} />
      </div>
      {(detail || children) && (
        <div className="flex flex-wrap items-center justify-between gap-x-3 gap-y-1 tabular-nums">
          {detail && (
            <span className="min-w-0 truncate text-muted-foreground" title={detail}>
              {detail}
            </span>
          )}
          {children}
        </div>
      )}
      {error && <p className="line-clamp-2 break-words text-destructive">{error}</p>}
    </div>
  );
}

function EvaluationResult({ run }: { run: EvalRun | EvalRunDetail }) {
  const summary = asRunSummary(run.summary);
  const active = isActiveRunStatus(run.status);
  const progress = run.progress;
  const score = summary.score;
  const detail =
    active && progress
      ? [progress.phase, progress.rows > 0 ? `${progress.done}/${progress.rows}` : null]
          .filter(Boolean)
          .join(" · ")
      : [
          summary.scored != null
            ? `${summary.scored}${summary.rows != null ? `/${summary.rows}` : ""} scored`
            : null,
          summary.errored ? `${summary.errored} errors` : null,
          summary.degraded ? `${summary.degraded} degraded` : null,
        ]
          .filter(Boolean)
          .join(" · ");
  return (
    <ResultLine
      baseline={run.isBaseline}
      detail={detail}
      error={run.error}
      model={run.resolvedModel || run.modelName || run.label}
      status={run.status}
    >
      {run.status === "completed" && (
        <span className="ml-auto inline-flex items-center gap-2">
          {score == null || !Number.isFinite(score) ? (
            "Not scored"
          ) : (
            <>
              {summary.trust?.trusted === false ? "Untrusted score" : "Score"}{" "}
              <ScoreChip value={score} />
            </>
          )}
        </span>
      )}
    </ResultLine>
  );
}

export function EvaluationPeek({ id }: { id: string }) {
  const { data: run, isPending } = useEvalRunQuery(id);
  const group = useEvalRunGroupQuery(run?.project, run?.group || undefined);
  if (isPending) return <Spinner size="sm" />;
  if (!run) return <p className="text-muted-foreground">Evaluation unavailable</p>;
  const siblings = group.data?.results.filter((item) => item.id !== run.id) ?? [];
  return (
    <div className="max-h-56 space-y-2 overflow-y-auto">
      {run.datasetName && (
        <p className="truncate text-muted-foreground" title={run.datasetName}>
          {run.datasetName.replace(/( · [a-f\d]{8})-(?:[a-f\d]{4}-){3}[a-f\d]{12}$/i, "$1")}
        </p>
      )}
      <EvaluationResult run={run} />
      {siblings.map((item) => (
        <EvaluationResult key={item.id} run={item} />
      ))}
      {group.isLoading && <Spinner size="sm" />}
      {group.isError && <p className="text-muted-foreground">Comparison unavailable</p>}
    </div>
  );
}

function TrainingResult({ job }: { job: FinetuningJobList }) {
  const progress = parseFinetuningProgress(job.progress);
  const steps = progress?.trained_steps;
  const total = progress?.total_steps;
  const loss = progress?.eval_loss ?? progress?.train_loss;
  const finished = job.status === "succeeded";
  const scores: FinetuningJudgeEvalRow[] = Array.isArray(job.progress?.judge_evals)
    ? job.progress.judge_evals
    : [];
  const final = scores.find((row) => row.kind === "final" && Number.isFinite(row.aggregate_score));
  const detail = [
    !isTerminalFinetuningStatus(job.status) ? stageLabel(progress) : null,
    steps != null ? `${steps}${total != null ? `/${total}` : ""} steps` : null,
    loss != null && Number.isFinite(loss)
      ? `${progress?.eval_loss != null ? "Eval" : "Train"} loss ${loss.toFixed(4)}`
      : null,
  ]
    .filter(Boolean)
    .join(" · ");
  const output = job.outputModelName;
  const checkpoint = output?.startsWith("modal/ft-") && output.endsWith("/final");
  return (
    <ResultLine
      detail={detail}
      error={job.status === "failed" ? userFacingJobError(job.errorMessage) : undefined}
      model={job.baseModel}
      status={job.status}
    >
      {finished && (output || job.modelWeightsLocation) && (
        <span className="min-w-0 truncate" title={output || undefined}>
          {checkpoint ? "Final checkpoint" : output ? `Output · ${output}` : "Checkpoint saved"}
        </span>
      )}
      {finished && final && (
        <span className="inline-flex items-center gap-2">
          Final score <ScoreChip value={final.aggregate_score} />
        </span>
      )}
    </ResultLine>
  );
}

export function TrainingPeek({ id }: { id: string }) {
  const { data, isPending } = useFinetuningRunJobsQuery(id);
  if (isPending) return <Spinner size="sm" />;
  if (!data?.length) return <p className="text-muted-foreground">Training run unavailable</p>;
  return (
    <div className="max-h-56 space-y-2 overflow-y-auto">
      {data.map((job) => (
        <TrainingResult job={job} key={job.id} />
      ))}
    </div>
  );
}
