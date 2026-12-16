import { useEffect, useMemo, useState } from "react";

import {
  buildExperimentSnapshot,
  type ExperimentSnapshot,
} from "@/components/finetuning/job-snapshot";
import { scrubInfraLeak } from "@/components/finetuning/train/model-config";
import { Button } from "@/components/ui/button";
import { Slider } from "@/components/ui/slider";
import type { LossCurveData } from "@/hooks/use-finetuning";
import { parseFinetuningProgress } from "@/lib/finetuning-progress";
import type { FinetuningJob, FinetuningJobList } from "@/openapi";

type RecordedEvent = {
  id: string;
  ts: number;
  message: string;
  kind: "stage" | "progress" | "status" | "log";
  stage?: string;
  status?: string;
  step?: number;
  percent?: number;
  loss?: number;
  completed?: number;
  total?: number;
  unit?: string;
  download?: { pct?: number; downloaded_gb?: number; total_gb?: number };
};

const STAGE_MESSAGES: Record<string, string> = {
  "Base model weights ready; starting training worker": "starting_training_worker",
  "Building row selections": "building_selections",
  "Building training dataset": "building_training_dataset",
  "Building validation dataset": "building_validation_dataset",
  "Checking base model weights and downloading missing files": "preparing_base_model",
  "Checking pinned data and model configuration": "checking_training_configuration",
  "Configuring adapters": "configuring_adapters",
  "Initialising trainer": "initializing_trainer",
  "Initialising training runtime": "initializing_training_runtime",
  "Loading base model onto GPU": "loading_model",
  "Loading base model onto GPU…": "loading_model",
  "Loading model": "loading_model",
  "Loading training dataset": "loading_training_dataset",
  "Row selections uploaded; awaiting provider progress": "waiting_for_materialization",
  "Splitting and exporting training rows": "exporting_training_rows",
  "Staging training files": "staging_training_files",
  "Starting optimiser": "starting_optimizer",
  "Training files validated; submitting job": "submitting_training_job",
  "Training started": "training",
  "Uploading row selections": "uploading_selections",
  "Validating training files": "validating_training_files",
  "Verifying training tokenizer": "verifying_training_tokenizer",
};

function finiteNumber(value: unknown): number | undefined {
  return typeof value === "number" && Number.isFinite(value) ? value : undefined;
}

function fields(value: unknown): Record<string, unknown> {
  return value && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {};
}

function recordedStage(message: string, value: unknown): string | undefined {
  const stage = fields(value).stage;
  if (typeof stage === "string" && stage) return stage;
  if (message.startsWith("Stage: ")) return message.slice(7);
  if (message.startsWith("Downloading base model")) return "downloading_base_model";
  return STAGE_MESSAGES[message];
}

export function recordedTrainingEvents(job: FinetuningJob | undefined): RecordedEvent[] {
  if (!job) return [];
  const events: RecordedEvent[] = (job.events ?? []).map((event) => {
    const data = fields(event.data);
    const rawDownload = fields(data.download);
    const download = {
      downloaded_gb: finiteNumber(rawDownload.downloaded_gb),
      pct: finiteNumber(rawDownload.pct),
      total_gb: finiteNumber(rawDownload.total_gb),
    };
    return {
      completed: finiteNumber(data.completed),
      download: Object.values(download).some((value) => value != null) ? download : undefined,
      id: event.id,
      kind:
        event.eventType === "progress"
          ? "progress"
          : event.eventType === "status_change"
            ? "status"
            : "log",
      loss: finiteNumber(data.train_loss),
      message: scrubInfraLeak(event.message),
      percent: finiteNumber(data.percent),
      stage: typeof data.stage === "string" ? data.stage : undefined,
      status: typeof data.status === "string" ? data.status : undefined,
      step: finiteNumber(data.step),
      total: finiteNumber(data.total),
      ts: event.createdAt.getTime(),
      unit: typeof data.unit === "string" ? data.unit : undefined,
    };
  });
  const progress = parseFinetuningProgress(job.progress);
  for (const [index, entry] of (progress?.activity ?? []).entries()) {
    if (entry.ts == null || entry.kind === "progress") continue;
    const stage = recordedStage(entry.message, entry);
    if (!stage) continue;
    events.push({
      id: `stage-${index}`,
      kind: "stage",
      message: scrubInfraLeak(entry.message),
      stage,
      ts: entry.ts,
    });
  }
  return events.sort((a, b) => a.ts - b.ts);
}

export function useTrainingReplay(job: FinetuningJob | undefined, active: boolean) {
  const events = useMemo(() => recordedTrainingEvents(job), [job]);
  const [index, setIndex] = useState(0);
  const [playing, setPlaying] = useState(true);
  useEffect(() => {
    if (!active || !playing || events.length < 2 || index >= events.length - 1) return;
    const timer = window.setTimeout(() => setIndex((current) => current + 1), 750);
    return () => window.clearTimeout(timer);
  }, [active, events.length, index, playing]);
  const current = Math.min(index, Math.max(0, events.length - 1));
  return { current, events, playing, setIndex, setPlaying };
}

export function replayExperimentSnapshot(
  source: FinetuningJobList,
  events: RecordedEvent[],
  index: number,
  color: string
): ExperimentSnapshot {
  const visible = events.slice(0, index + 1);
  const last = visible.at(-1);
  let status = "queued";
  let stage: string | undefined;
  let step: number | undefined;
  let percent: number | undefined;
  let measurement: { completed: number; total: number; unit?: string } | undefined;
  let download: RecordedEvent["download"];
  const lossPoints: Array<{ step: number; loss: number }> = [];
  for (const event of visible) {
    if (event.status) status = event.status;
    if (event.stage && event.stage !== stage) {
      stage = event.stage;
      measurement = undefined;
    }
    if (event.completed != null && event.total != null) {
      measurement = {
        completed: event.completed,
        total: event.total,
        unit: event.unit,
      };
    }
    if (event.download && Object.keys(event.download).length > 0) download = event.download;
    if (event.kind === "progress" && event.step != null) {
      step = event.step;
      if (step > 0) {
        stage = undefined;
        measurement = undefined;
      }
      if (event.loss != null) lossPoints.push({ loss: event.loss, step });
    }
    if (event.percent != null && event.percent >= 0 && event.percent <= 100) {
      percent = event.percent;
    }
  }
  if (index >= events.length - 1 && ["succeeded", "failed", "cancelled"].includes(source.status)) {
    status = source.status;
    stage = undefined;
    measurement = undefined;
  }
  const sourceProgress = parseFinetuningProgress(source.progress);
  const progress = {
    activity: visible.map((event) => ({
      kind: event.kind === "stage" ? "stage" : "log",
      message: event.message,
      ts: event.ts,
    })),
    diagnostics: stage ? { stage, ...measurement } : undefined,
    download,
    phase: step != null ? "training" : "preparing",
    stage,
    total_steps: sourceProgress?.total_steps ?? null,
    trained_steps: step ?? null,
  };
  const curves: LossCurveData = {
    epochs: [],
    progress: { ...progress, percent: percent ?? null },
    steps: lossPoints.map((point) => point.step),
    train_loss: lossPoints.map((point) => point.loss),
    valid_loss: lossPoints.map(() => null),
  };
  const job = {
    ...source,
    progress,
    status: status as FinetuningJobList["status"],
  };
  const snapshot = buildExperimentSnapshot(job, curves, color);
  return {
    ...snapshot,
    percent: percent ?? null,
    terminal: ["succeeded", "failed", "cancelled"].includes(status) && last != null,
  };
}

export function TrainingReplayControls({
  events,
  current,
  playing,
  setIndex,
  setPlaying,
}: ReturnType<typeof useTrainingReplay>) {
  const finished = current >= events.length - 1;
  return (
    <div className="flex flex-wrap items-center gap-3 border border-info/40 bg-info/5 p-3 text-xs">
      <span className="font-medium text-info">Dev replay · saved events</span>
      {events.length === 0 ? (
        <span className="text-muted-foreground">No recorded setup or progress events</span>
      ) : (
        <>
          <Button
            disabled={events.length < 2}
            onClick={() => {
              if (finished) setIndex(0);
              setPlaying(!playing || finished);
            }}
            size="sm"
            variant="secondary"
          >
            {playing && !finished ? "Pause" : finished ? "Replay" : "Continue"}
          </Button>
          <Slider
            aria-label="Recorded training event"
            className="min-w-32 flex-1"
            max={events.length - 1}
            min={0}
            onValueChange={([value]) => {
              setIndex(value);
              setPlaying(false);
            }}
            step={1}
            value={[current]}
          />
          <span className="shrink-0 font-mono tabular-nums text-muted-foreground">
            {current + 1}/{events.length}
          </span>
        </>
      )}
    </div>
  );
}
