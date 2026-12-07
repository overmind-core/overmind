// @vitest-environment jsdom
// covers: console-logic
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";

import { EvalRunFromJSON, EvalSetFromJSON } from "@/openapi";
import { BenchmarkCard, benchmarkHistory } from "./benchmark-card";

afterEach(cleanup);
const run = (id: string, date: string, score: number, dataset = "data") =>
  EvalRunFromJSON({
    completed_at: date,
    created_at: date,
    dataset,
    eval_set: "set",
    id,
    judge_model: "judge",
    matrix: [{ name: "Correct", source: "Is it correct?" }],
    mode: "score",
    status: "completed",
    summary: { metrics: { Correct: { mean: score, n: 10 } }, score },
  });
it("compares completed runs with the same data and rubric, retaining zero scores", () => {
  const previous = run("previous", "2026-11-24", 0.5);
  const different = run("different", "2026-11-25", 0.9, "other-data");
  const latest = run("latest", "2026-11-26", 0);
  expect(benchmarkHistory([previous, latest, different], "set")).toEqual({ latest, previous });
  render(
    <BenchmarkCard
      criteria={[]}
      error={false}
      loading={false}
      onEdit={() => {}}
      runs={[previous, latest, different]}
      set={EvalSetFromJSON({ id: "set", name: "Quality" })}
    />
  );
  expect(screen.getAllByText("0.0%")).toHaveLength(2);
  expect(screen.getByText("-50.0 points from previous run")).toBeTruthy();
});
it("does not invent a change for a different rubric or missing score", () => {
  const previous = run("previous", "2026-11-24", 0.5);
  const latest = {
    ...run("latest", "2026-11-26", 0),
    matrix: [{ name: "Changed" }],
    summary: null,
  };
  expect(benchmarkHistory([previous, latest], "set").previous).toBeUndefined();
  render(
    <BenchmarkCard
      criteria={[]}
      error={false}
      loading={false}
      onEdit={() => {}}
      runs={[previous, latest]}
      set={EvalSetFromJSON({ id: "set", name: "Quality" })}
    />
  );
  expect(screen.getByText("No comparable previous run")).toBeTruthy();
  expect(screen.queryByText("0.0%")).toBeNull();
});
