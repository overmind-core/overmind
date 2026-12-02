import { useState } from "react";

import { useMutation, useQueryClient } from "@tanstack/react-query";

import apiClient from "@/client";
import { CriteriaCard, type Criterion, saveBlocker } from "@/components/evaluations/criteria-card";
import { Button } from "@/components/ui/button";
import { errorMessage } from "@/lib/notify";
import type { EvalSet } from "@/openapi";
import type { EvalSetDraftNode } from "./types";

const LABELS = { added: "Added", changed: "Changed", removed: "Removed" };

/** What a draft changes in the set it amends, by criterion name. */
export function draftChanges(before: Criterion[], after: Criterion[]) {
  const old = new Map(before.map((criterion) => [criterion.name, criterion]));
  const names = new Set(after.map((criterion) => criterion.name));
  return {
    added: after.filter((c) => !old.has(c.name)).map((c) => c.name),
    changed: after
      .filter((c) => old.has(c.name) && JSON.stringify(old.get(c.name)) !== JSON.stringify(c))
      .map((c) => c.name),
    removed: before.filter((c) => !names.has(c.name)).map((c) => c.name),
  };
}

function Changes({
  before,
  after,
  name,
}: {
  before: Criterion[];
  after: Criterion[];
  name: string;
}) {
  const changes = draftChanges(before, after);
  const lines = (["added", "changed", "removed"] as const).filter((kind) => changes[kind].length);
  return (
    <div className="space-y-0.5 text-xs text-muted-foreground">
      <p>Changes to {name}</p>
      {lines.length ? (
        lines.map((kind) => (
          <p key={kind}>
            {LABELS[kind]}: {changes[kind].join(", ")}
          </p>
        ))
      ) : (
        <p>No criterion changed</p>
      )}
    </div>
  );
}

/** The agent's drafted eval set: the person edits it, then saves it as a new set or rejects
 * it. Either answer reaches the agent as the person's reply. */
export function EvalSetDraftReview({
  answered,
  node,
  onAnswer,
  sending,
}: {
  answered: boolean;
  node: EvalSetDraftNode;
  onAnswer: (text: string, values: Record<string, unknown>) => void;
  sending: boolean;
}) {
  const queryClient = useQueryClient();
  const [name, setName] = useState(node.name);
  const [criteria, setCriteria] = useState<Criterion[]>(node.criteria);
  // A saved set whose reply did not send is sent again, never saved twice.
  const [saved, setSaved] = useState<EvalSet | null>(null);
  const reply = (set: EvalSet) =>
    onAnswer(`Saved eval set ${set.name}.`, { name: set.name, saved: set.id });
  const save = useMutation({
    mutationFn: () =>
      apiClient.evalSets.evalSetsCreate({
        evalSetRequest: {
          capability: node.capability,
          criteria: criteria.map((c) => ({ ...c, name: c.name.trim() })),
          description: node.description,
          name: name.trim(),
          project: node.project,
        },
      }),
    onSuccess: async (set) => {
      setSaved(set);
      reply(set);
      await queryClient.invalidateQueries({ queryKey: ["eval-sets"] });
    },
  });
  const editable = !answered && !saved;
  const blocker = saveBlocker(name, criteria);
  const busy = answered || sending || save.isPending;
  return (
    <div className="space-y-3">
      {node.amends && (
        <Changes after={criteria} before={node.amends.criteria} name={node.amends.name} />
      )}
      <CriteriaCard
        criteria={criteria}
        description={node.description || undefined}
        name={name}
        onChange={editable ? setCriteria : undefined}
        onNameChange={editable ? setName : undefined}
      />
      <div className="flex items-center gap-2">
        <p aria-live="polite" className="mr-auto text-xs text-muted-foreground">
          {answered
            ? "Response sent"
            : save.error
              ? errorMessage(save.error, "Could not save the eval set.")
              : saved
                ? `Saved ${saved.name}`
                : blocker}
        </p>
        <Button
          disabled={busy || !!saved}
          onClick={() => onAnswer("Rejected the drafted eval set.", { rejected: true })}
          size="xs"
          variant="secondary"
        >
          Reject
        </Button>
        <Button
          disabled={busy || (!saved && !!blocker)}
          onClick={() => (saved ? reply(saved) : save.mutate())}
          size="xs"
        >
          {save.isPending ? "Saving…" : "Save eval set"}
        </Button>
      </div>
    </div>
  );
}
