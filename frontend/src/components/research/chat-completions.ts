import { activeRun, type ExperimentRecord, type ExperimentRun } from "./document";

export function experimentCompletions(record: ExperimentRecord, run?: ExperimentRun): string[] {
  if (!run) return ["Review this experiment plan and suggest the next step."];
  if (activeRun(run)) return ["Summarize progress and flag anything that needs my input."];
  if (["blocked", "unmet", "exhausted", "cancelled"].includes(run.state))
    return ["Explain what stopped this experiment and suggest the next step."];
  const completed = run.nodes.filter(
    (node) => node.current && node.state === "completed" && node.completed_at
  );
  const blocks = record.document.nodes.filter((block) =>
    completed.some((node) => node.node === block.id)
  );
  const evaluated = [...blocks]
    .reverse()
    .find((block) => ["evaluate", "compare"].includes(block.kind));
  if (evaluated)
    return [`Explain the results of “${evaluated.title}” and where the model still falls short.`];
  const trained = [...blocks].reverse().find((block) => block.kind === "train");
  if (trained)
    return [`Evaluate “${trained.title}” against the baseline on the same held-out data.`];
  const prepared = [...blocks]
    .reverse()
    .find((block) => ["transform", "split", "check_data"].includes(block.kind));
  if (prepared) return [`Check “${prepared.title}” for leakage and readiness for model training.`];
  return ["Summarize the experiment outcome and suggest the next step."];
}
