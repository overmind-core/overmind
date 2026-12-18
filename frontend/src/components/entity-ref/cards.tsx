// Query keys are shared with each vertical's own detail query where the shape
// matches, so opening the real page after a hover is already warm.

import { useQuery } from "@tanstack/react-query";

import apiClient from "@/client";
import { SOURCE_KIND_LABEL } from "@/components/datasets/badges";
import {
  EntityCardMissing,
  EntityCardShell,
  EntityCardSkeleton,
  Row,
} from "@/components/entity-ref/shell";
import { asRunSummary } from "@/components/evaluations/run-comparison";
import { userFacingJobError } from "@/components/finetuning/train/model-config";
import { CreditsAmount } from "@/components/ui/credits";
import { DateTime } from "@/components/ui/datetime";
import { DeltaChip, fromScore } from "@/components/ui/delta-chip";
import { BlockProgress, StageBlocks } from "@/components/ui/stage-blocks";
import { datasetDetailQuery } from "@/hooks/use-datasets";
import { useLiveDetail } from "@/hooks/use-live-detail";
import { useTrainingSteps } from "@/hooks/use-training-steps";
import { jobCostUsd } from "@/lib/finetuning-cost";
import {
  parseFinetuningProgress,
  stageLabel,
  trainingSetupMeasurement,
  trainingSetupStage,
} from "@/lib/finetuning-progress";
import { StatusBadge } from "@/lib/job-status";
import { traceClient } from "@/lib/otel-rpc/connect";
import { scorePct } from "@/lib/utils";
import type { EvalRunProgress } from "@/openapi";

const TERMINAL = new Set(["cancelled", "completed", "failed", "partially_completed", "succeeded"]);

function livePoll(status: unknown) {
  return typeof status === "string" && !TERMINAL.has(status) ? 5_000 : (false as const);
}

function isTerminal(status: unknown) {
  return typeof status === "string" && TERMINAL.has(status);
}

const PHASE_LABEL: Record<string, string> = {
  generating: "Generating",
  preparing: "Preparing",
  scoring: "Scoring",
};

export function evalProgressLabel(progress: EvalRunProgress | null): string | null {
  if (!progress) return null;
  const phase = PHASE_LABEL[progress.phase] ?? progress.phase;
  return progress.rows > 0 ? `${phase} ${progress.done}/${progress.rows}` : phase;
}

type JudgeRow = {
  kind: string;
  aggregate_score?: number | null;
  baseline_delta?: number | null;
};

export function pickJudgeHeadline(rows: JudgeRow[]): JudgeRow | null {
  const final = rows.find((e) => e.kind === "final" && e.aggregate_score != null) ?? null;
  if (final) return final;
  return (
    [...rows].reverse().find((e) => e.kind !== "baseline" && e.aggregate_score != null) ?? null
  );
}

export function CapabilityCard({ id, name }: { id: string; name: string }) {
  const { data, isPending } = useQuery({
    queryFn: () => apiClient.capabilities.capabilitiesRetrieve({ id }),
    queryKey: ["capability-detail", id],
  });
  if (isPending) return <EntityCardSkeleton kind="capability" name={name} />;
  if (!data) return <EntityCardMissing kind="capability" name={name} />;
  return (
    <EntityCardShell kind="capability" name={data.name || name}>
      {data.description ? (
        <p className="line-clamp-3 text-xs leading-relaxed text-muted-foreground">
          {data.description}
        </p>
      ) : null}
      <Row label="Model">{data.model}</Row>
      <Row label="Datapoints">{data.datasetSize?.toLocaleString()}</Row>
      <Row label="Source">{data.sourcePath}</Row>
    </EntityCardShell>
  );
}

export function DatasetCard({ id, name }: { id: string; name: string }) {
  const { data, isPending } = useQuery(datasetDetailQuery(id));
  if (isPending) return <EntityCardSkeleton kind="dataset" name={name} />;
  if (!data) return <EntityCardMissing kind="dataset" name={name} />;
  return (
    <EntityCardShell
      kind="dataset"
      name={data.name || name}
      subtitle={data.activeVersion ? `version ${data.activeVersion}` : "no version yet"}
    >
      <Row label="Rows">{(data.rows ?? 0).toLocaleString()}</Row>
      <Row label="Source">{SOURCE_KIND_LABEL[data.sourceKind] ?? data.sourceKind}</Row>
      <Row label="Created">{data.createdAt ? <DateTime value={data.createdAt} /> : null}</Row>
    </EntityCardShell>
  );
}

export function EvalRunCard({
  id,
  name,
  evaluationFormat,
}: {
  id: string;
  name: string;
  evaluationFormat?: "decision";
}) {
  return evaluationFormat === "decision" ? (
    <DecisionEvalRunCard id={id} name={name} />
  ) : (
    <ChatEvalRunCard id={id} name={name} />
  );
}

function DecisionEvalRunCard({ id, name }: { id: string; name: string }) {
  const { data, isPending } = useQuery({
    queryFn: () => apiClient.nativeEvaluations.nativeEvaluationsRetrieve({ id }),
    queryKey: ["native-evaluation", id],
  });
  useLiveDetail("native-evaluation", id, !!data && !data.deletedAt && !isTerminal(data.state));
  if (isPending) return <EntityCardSkeleton kind="evalRun" name={name} />;
  if (!data) return <EntityCardMissing kind="evalRun" name={name} />;
  return (
    <EntityCardShell
      footer={<StatusBadge fallback="pending" status={data.deletedAt ? "deleted" : data.state} />}
      kind="evalRun"
      name={data.name || name}
    >
      <Row label="Dataset">{data.finalSuite?.datasetName}</Row>
      <Row label="Calibration">{data.calibrationSuite?.datasetName}</Row>
      <Row label="Models">{data.config?.participants?.length}</Row>
      <Row label="Decisions">{data.finalSuite?.rows}</Row>
    </EntityCardShell>
  );
}

function ChatEvalRunCard({ id, name }: { id: string; name: string }) {
  const { data, isPending } = useQuery({
    queryFn: () => apiClient.evalRuns.evalRunsRetrieve({ id }),
    queryKey: ["eval-run", id],
  });
  useLiveDetail("eval-run", id, !!data && !isTerminal(data.status));
  if (isPending) return <EntityCardSkeleton kind="evalRun" name={name} />;
  if (!data) return <EntityCardMissing kind="evalRun" name={name} />;

  const terminal = isTerminal(data.status);
  const progressLabel = !terminal ? evalProgressLabel(data.progress) : null;
  const score = terminal ? asRunSummary(data.summary).score : null;
  const headline = score != null ? { label: "Score", pct: scorePct(score) } : null;

  return (
    <EntityCardShell
      footer={
        <>
          <StatusBadge fallback="pending" status={data.status} />
          {progressLabel ? (
            <span className="text-xs tabular-nums text-muted-foreground">{progressLabel}</span>
          ) : headline ? (
            <span className="text-xs tabular-nums text-foreground">{headline.pct}%</span>
          ) : null}
        </>
      }
      kind="evalRun"
      name={data.name || name}
    >
      {progressLabel && data.progress && data.progress.rows > 0 && (
        <BlockProgress
          label={progressLabel}
          percent={(100 * data.progress.done) / data.progress.rows}
        />
      )}
      <Row label="Capability">{data.capabilityName}</Row>
      <Row label="Dataset">{data.datasetName}</Row>
      {headline ? <Row label={headline.label}>{`${headline.pct}%`}</Row> : null}
    </EntityCardShell>
  );
}

export function JobCard({ id, name }: { id: string; name: string }) {
  const { data, isPending } = useQuery({
    queryFn: () => apiClient.finetuningJobs.finetuningJobsRetrieve({ id }),
    queryKey: ["finetuning-job", id],
  });
  useLiveDetail("finetuning-job", id, !!data && !isTerminal(data.status));
  const step = useTrainingSteps(id, data?.status === "running");
  if (isPending) return <EntityCardSkeleton kind="job" name={name} />;
  if (!data) return <EntityCardMissing kind="job" name={name} />;

  const recorded = (data.progress ?? {}) as Record<string, unknown>;
  const progress: Record<string, unknown> =
    step && (typeof recorded.trained_steps !== "number" || step.step > recorded.trained_steps)
      ? {
          ...recorded,
          percent: Math.round((100 * step.step) / step.total),
          total_steps: step.total,
          trained_steps: step.step,
        }
      : recorded;
  const terminal = isTerminal(data.status);
  const percent = typeof progress.percent === "number" ? `${progress.percent}%` : null;
  const cost = jobCostUsd(data);
  const parsed = parseFinetuningProgress(progress);
  const setup = !terminal && trainingSetupStage(parsed, data.status);
  const stage = stageLabel(parsed);
  const measurement = setup ? trainingSetupMeasurement(parsed) : null;

  const trained = typeof progress.trained_steps === "number" ? progress.trained_steps : null;
  const totalSteps = typeof progress.total_steps === "number" ? progress.total_steps : null;
  const trainingPercent =
    typeof progress.percent === "number"
      ? progress.percent
      : trained != null && totalSteps != null && totalSteps > 0
        ? (100 * trained) / totalSteps
        : null;
  const stepLabel =
    !terminal && trained != null
      ? totalSteps != null
        ? `${trained}/${totalSteps}`
        : String(trained)
      : null;
  const lossRaw =
    typeof progress.train_loss === "number"
      ? progress.train_loss
      : typeof progress.latest_train_loss === "number"
        ? progress.latest_train_loss
        : null;
  const lossLabel = !terminal && lossRaw != null ? lossRaw.toFixed(4) : null;

  const judgeRows = (Array.isArray(progress.judge_evals) ? progress.judge_evals : []) as JudgeRow[];
  const judge = terminal && data.status !== "failed" ? pickJudgeHeadline(judgeRows) : null;
  const failedMsg =
    data.status === "failed" && data.errorMessage?.trim()
      ? userFacingJobError(data.errorMessage).slice(0, 120)
      : null;

  return (
    <EntityCardShell
      footer={
        <>
          <StatusBadge fallback="queued" status={data.status} />
          {!terminal && percent ? (
            <span className="text-xs tabular-nums text-foreground">{percent}</span>
          ) : judge?.aggregate_score != null ? (
            <span className="text-xs tabular-nums text-foreground">
              {scorePct(judge.aggregate_score)}%
            </span>
          ) : null}
        </>
      }
      kind="job"
      name={data.name || name}
    >
      {setup ? (
        <>
          <Row label={stage ?? "Setting up"}>
            {measurement?.text ?? `Stage ${setup.current} of ${setup.total}`}
          </Row>
          <StageBlocks
            active
            {...setup}
            label={stage ?? "Training setup"}
            valueText={measurement?.text}
          />
        </>
      ) : !terminal && trainingPercent != null ? (
        <BlockProgress label="Training progress" percent={trainingPercent} />
      ) : null}
      <Row label="Base model">{data.baseModel}</Row>
      {stepLabel ? <Row label="Step">{stepLabel}</Row> : null}
      {lossLabel ? <Row label="Loss">{lossLabel}</Row> : null}
      {failedMsg ? <Row label="Error">{failedMsg}</Row> : null}
      {judge?.aggregate_score != null ? (
        <Row label="Score">{`${scorePct(judge.aggregate_score)}%`}</Row>
      ) : null}
      {judge?.baseline_delta != null ? (
        <Row label="vs baseline">
          <DeltaChip value={fromScore(judge.baseline_delta)} />
        </Row>
      ) : null}
      <Row label="Credits">{cost != null ? <CreditsAmount usd={cost} /> : null}</Row>
      {terminal ? (
        <Row label="Started">{data.startedAt ? <DateTime value={data.startedAt} /> : null}</Row>
      ) : null}
    </EntityCardShell>
  );
}

export function ModelCard({ id, name }: { id: string; name: string }) {
  const { data, isPending } = useQuery({
    queryFn: () => apiClient.deployedModels.deployedModelsRetrieve({ id }),
    queryKey: ["deployed-model", id],
    refetchInterval: (q) => livePoll((q.state.data as { status?: string } | undefined)?.status),
  });
  if (isPending) return <EntityCardSkeleton kind="model" name={name} />;
  if (!data) return <EntityCardMissing kind="model" name={name} />;
  return (
    <EntityCardShell
      footer={<StatusBadge fallback="pending" status={data.status} />}
      kind="model"
      name={data.modelId || name}
      subtitle={data.isLora ? "LoRA" : undefined}
    >
      <Row label="Base">{data.baseModelId}</Row>
      <Row label="GPU">{data.gpuType}</Row>
      <Row label="Requests">{data.requestCount?.toLocaleString()}</Row>
      <Row label="Last active">
        {data.lastActiveAt ? <DateTime value={data.lastActiveAt} /> : null}
      </Row>
    </EntityCardShell>
  );
}

export function ProjectCard({ id, name }: { id: string; name: string }) {
  const { data, isPending } = useQuery({
    queryFn: () => apiClient.projects.projectsRetrieve({ id }),
    queryKey: ["project", id],
  });
  if (isPending) return <EntityCardSkeleton kind="project" name={name} />;
  if (!data) return <EntityCardMissing kind="project" name={name} />;
  return (
    <EntityCardShell kind="project" name={data.name || name}>
      {data.slug ? <p className="font-mono text-xs text-muted-foreground">{data.slug}</p> : null}
    </EntityCardShell>
  );
}

export function TraceCard({ id, name }: { id: string; name: string }) {
  const { data, isPending } = useQuery({
    queryFn: () => traceClient.getTrace({ traceId: id }),
    queryKey: ["trace-summary", id],
  });
  if (isPending) return <EntityCardSkeleton kind="trace" name={name} />;
  if (!data) return <EntityCardMissing kind="trace" name={name} />;
  const spans = data.spans?.length ?? data.spanCount;
  return (
    <EntityCardShell kind="trace" name={name}>
      <Row label="Spans">{spans?.toLocaleString()}</Row>
    </EntityCardShell>
  );
}
