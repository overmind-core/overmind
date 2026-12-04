import type { TrainingExecution } from "@/openapi";

export interface HistoryEntry {
  id: string;
  title: string;
  author: string;
  automated: boolean;
  createdAt: Date | string;
  state: string;
  reason?: string;
  details: string[];
}

export const record = (value: unknown): Record<string, unknown> =>
  value && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {};
const text = (value: unknown) => (typeof value === "string" ? value : undefined);
const label = (value: string) => value.replaceAll("_", " ");
const actionNames: Record<string, string> = {
  assessment: "Assess training outcome",
  checkpoint: "Save checkpoint",
  conclude: "Conclude training",
  continue: "Continue training",
  control: "Request training change",
  diagnose: "Investigate training",
  evaluate: "Evaluate checkpoint",
  finish: "Finish training",
  inspect: "Inspect training evidence",
  recommend: "Propose next action",
  repair: "Repair training program",
  review: "Review training",
  rollback: "Recover checkpoint",
  set_clip_norm: "Change gradient clipping",
  set_learning_rate: "Change learning rate",
  setup: "Prepare training program",
  stop: "Stop training",
  trial: "Start training trial",
  wait: "Continue monitoring",
};
const title = (value: string) => actionNames[value] ?? label(value);

export function trainingHistory(job: string, executions: TrainingExecution[]): HistoryEntry[] {
  const controls = executions
    .filter((execution) => execution.job === job)
    .flatMap((execution) => execution.controls)
    .filter((control) => control.origin === "agent");
  const entries: HistoryEntry[] = [];
  for (const control of controls) {
    const verification = record(control.verification);
    const args = record(control.arguments);
    entries.push({
      author: "Overmind monitor agent",
      automated: true,
      createdAt: control.createdAt,
      details: [
        Object.entries(args)
          .map(([key, value]) => `${label(key)}: ${JSON.stringify(value)}`)
          .join(" · "),
        control.acknowledgedAt
          ? `Acknowledged: ${control.acknowledgedAt.toISOString()}`
          : undefined,
        text(verification.outcome)
          ? `Verification: ${label(String(verification.outcome))}`
          : undefined,
        text(verification.reason),
        typeof verification.before === "number" && typeof verification.after === "number"
          ? `${text(verification.metric) ?? "Measured value"}: ${verification.before} → ${verification.after}`
          : undefined,
        text(record(verification.incumbent_comparison).outcome)
          ? `Compared with best checkpoint: ${text(record(verification.incumbent_comparison).outcome)}`
          : undefined,
        text(verification.causal_benefit)
          ? `Causal benefit: ${text(verification.causal_benefit)}`
          : undefined,
        text(verification.scope),
      ].filter((value): value is string => !!value),
      id: `control:${control.id}`,
      reason: control.reason,
      state: label(control.state),
      title: title(control.operation),
    });
  }
  return entries;
}
