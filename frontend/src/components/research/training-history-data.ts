import type { TrainingAgent } from "@/openapi";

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
const label = (value: string) => value.replaceAll("_", " ");
const actionNames: Record<string, string> = {
  checkpoint: "Save checkpoint",
  finish: "Finish training",
  restore_checkpoint: "Recover checkpoint",
  set_clip_norm: "Change gradient clipping",
  set_learning_rate: "Change learning rate",
  stop: "Stop training",
};
const title = (value: string) => actionNames[value] ?? label(value);
const reviewActionNames: Record<string, string> = {
  continue: "Continue training",
  finish: "Finish training",
  refused: "Change not applied",
  restore_checkpoint: "Recover checkpoint",
  set_clip_norm: "Change gradient clipping",
  set_learning_rate: "Change learning rate",
  stop: "Stop training",
};
const briefReason = (value: string) =>
  value.split(/\n\s*\n/)[0]?.match(/^.*?[.!?](?=\s|$)/)?.[0] ?? value.split(/\n\s*\n/)[0];

/** A run's training agent: its reviews of the measured checks and the changes it made. */
export function trainingHistory(agent: TrainingAgent | undefined): HistoryEntry[] {
  if (!agent) return [];
  const reviews = agent.reviews.map(
    (review): HistoryEntry => ({
      author: "Overmind training agent",
      automated: true,
      createdAt: review.completedAt ?? review.createdAt,
      details: [review.error ?? ""].filter(Boolean),
      id: `review:${review.id}`,
      reason: review.summary ? briefReason(review.summary) : undefined,
      state: label(review.state ?? ""),
      title:
        review.reason === "setup"
          ? "Set up recipe"
          : `${reviewActionNames[review.decision ?? ""] ?? "Review training"}${
              review.step == null ? "" : ` · step ${review.step}`
            }`,
    })
  );
  const controls = agent.controls
    .filter((control) => control.author === "agent")
    .map((control): HistoryEntry => {
      const result = record(control.result);
      return {
        author: "Overmind training agent",
        automated: true,
        createdAt: control.createdAt,
        details: [
          Object.entries(record(control.arguments))
            .map(([key, value]) => `${label(key)}: ${JSON.stringify(value)}`)
            .join(" · "),
          control.step == null ? "" : `Applied at step ${control.step}`,
          typeof result.error === "string" ? `Not applied: ${result.error}` : "",
        ].filter(Boolean),
        id: `control:${control.id}`,
        reason: control.reason || undefined,
        state: label(control.state ?? "requested"),
        title: title(control.operation),
      };
    });
  return [...reviews, ...controls].sort(
    (a, b) => new Date(a.createdAt).getTime() - new Date(b.createdAt).getTime()
  );
}
