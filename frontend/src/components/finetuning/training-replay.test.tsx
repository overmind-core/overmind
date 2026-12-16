// @vitest-environment jsdom
// covers: measured-facts
import { expect, it } from "vitest";

import { trainingSetupMeasurement } from "@/lib/finetuning-progress";
import type { FinetuningJob, FinetuningJobList } from "@/openapi";
import { recordedTrainingEvents, replayExperimentSnapshot } from "./training-replay";

const detail = {
  events: [
    {
      createdAt: new Date("2026-01-01T10:03:00Z"),
      data: { status: "deploying" },
      eventType: "status_change",
      id: "deploy",
      message: "Deploying model",
    },
    {
      createdAt: new Date("2026-01-01T10:02:00Z"),
      data: { percent: 25, step: 10, train_loss: 1.2345 },
      eventType: "progress",
      id: "progress",
      message: "step 10",
    },
    {
      createdAt: new Date("2026-01-01T10:00:00Z"),
      data: { status: "preparing" },
      eventType: "status_change",
      id: "prepare",
      message: "Preparing dataset",
    },
  ],
  progress: {
    activity: [
      { kind: "stage", message: "Loading model", ts: new Date("2026-01-01T10:01:00Z").getTime() },
    ],
  },
} as unknown as FinetuningJob;

const job = {
  baseModel: "qwen/qwen3-8b",
  createdAt: new Date("2026-01-01T10:00:00Z"),
  id: "job",
  name: "Recorded run",
  progress: { total_steps: 40 },
  status: "succeeded",
} as unknown as FinetuningJobList;

it("replays recorded setup stages and measured steps on the run snapshot", () => {
  const events = recordedTrainingEvents(detail);
  expect(events.map((event) => event.message)).toEqual([
    "Preparing dataset",
    "Loading model",
    "step 10",
    "Deploying model",
  ]);

  const setup = replayExperimentSnapshot(job, events, 1, "var(--chart-1)");
  expect(setup.job.status).toBe("preparing");
  expect(setup.liveProgress?.stage).toBe("loading_model");
  expect(setup.percent).toBeNull();
  expect(setup.progress.trained_steps).toBeNull();

  const training = replayExperimentSnapshot(job, events, 2, "var(--chart-1)");
  expect(training.progress.trained_steps).toBe(10);
  expect(training.percent).toBe(25);
  expect(training.currentLoss).toBe(1.2345);
  expect(training.liveProgress?.stage).toBeUndefined();

  const complete = replayExperimentSnapshot(job, events, 3, "var(--chart-1)");
  expect(complete.job.status).toBe("succeeded");
});

it("replays measured preparation counts from recorded progress events", () => {
  const measured = {
    events: [
      {
        createdAt: new Date("2026-01-01T10:00:00Z"),
        data: { status: "preparing" },
        eventType: "status_change",
        id: "prepare",
        message: "Preparing dataset",
      },
      {
        createdAt: new Date("2026-01-01T10:01:00Z"),
        data: { completed: 250, stage: "tokenizing", total: 1000, unit: "rows" },
        eventType: "progress",
        id: "tokenizing",
        message: "Tokenizing · 250 / 1,000 rows",
      },
    ],
    progress: { activity: [] },
  } as unknown as FinetuningJob;
  const events = recordedTrainingEvents(measured);
  const snapshot = replayExperimentSnapshot(
    { ...job, status: "running" },
    events,
    1,
    "var(--chart-1)"
  );
  expect(snapshot.liveProgress?.stage).toBe("tokenizing");
  expect(trainingSetupMeasurement(snapshot.liveProgress)?.text).toBe("250 / 1,000 rows");
});
