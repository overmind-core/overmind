import { useState } from "react";

import api from "@/client";
import { AgentRunTree } from "@/components/ai-components/agent-run-tree";
import { CursorQuestionsPanel } from "@/components/ai-components/cursor-questions-panel";
import { ResearchReport } from "@/components/ai-components/research-report";
import { Alert } from "@/components/ui/alert";
import { errorMessage } from "@/lib/notify";
import { type AgentTaskDetail, AgentTaskDetailFromJSON } from "@/openapi";

function participantsOf(task: AgentTaskDetail): AgentTaskDetail[] {
  const rows = task.result?.participants;
  if (!Array.isArray(rows)) return [];
  return rows.map((row) => AgentTaskDetailFromJSON(row));
}

export function familyOf(tasks: AgentTaskDetail[]): AgentTaskDetail[] {
  const seen = new Set<string>();
  const family: AgentTaskDetail[] = [];
  const add = (task: AgentTaskDetail) => {
    if (seen.has(task.id)) return;
    seen.add(task.id);
    family.push(task);
  };
  for (const task of tasks) {
    add(task);
    for (const member of participantsOf(task)) add(member);
  }
  return family;
}

export function AgentTaskActivity({
  tasks,
  onUpdate,
  showResult = true,
  durationMs,
  costUsd,
}: {
  tasks: AgentTaskDetail[];
  onUpdate: () => Promise<unknown>;
  showResult?: boolean;
  durationMs?: number | null;
  costUsd?: number | null;
}) {
  const [error, setError] = useState<string>();
  const [pendingId, setPendingId] = useState<string>();

  const stop = async (task: AgentTaskDetail) => {
    setError(undefined);
    setPendingId(task.id);
    try {
      await api.agentTasks.agentTasksCancelCreate({ id: task.id });
      await onUpdate();
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setPendingId(undefined);
    }
  };

  const family = familyOf(tasks);
  const ids = new Set(family.map((task) => task.id));
  const roots = family.filter((task) => !task.parent || !ids.has(task.parent));
  const questionDecisions = family.flatMap((task) =>
    task.decisions
      .filter((decision) => decision.kind === "question")
      .map((decision) => ({ decision, task }))
  );

  return (
    <section aria-label="Agent activity" className="min-w-0 space-y-4">
      {roots.map((root) => (
        <div className="space-y-4" key={root.id}>
          <AgentRunTree
            onStop={() => void stop(root)}
            root={root}
            stopping={pendingId === root.id}
            tasks={family}
          />

          {showResult && (
            <ResearchReport costUsd={costUsd} durationMs={durationMs} root={root} tasks={family} />
          )}
        </div>
      ))}

      {questionDecisions.map(({ decision }) => {
        const answers =
          decision.answer && typeof decision.answer === "object"
            ? Object.fromEntries(
                Object.entries(decision.answer as Record<string, unknown>).map(([k, v]) => [
                  k,
                  String(v ?? ""),
                ])
              )
            : undefined;
        const panelState: "pending" | "answered" | "cancelled" =
          decision.state === "answered"
            ? "answered"
            : decision.state === "cancelled"
              ? "cancelled"
              : "pending";
        return (
          <CursorQuestionsPanel
            answers={answers}
            disabled
            key={decision.id}
            onSubmit={async () => undefined}
            questions={decision.questions}
            state={panelState}
          />
        );
      })}

      {error && <Alert variant="destructive">{error}</Alert>}
    </section>
  );
}
