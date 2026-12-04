import { useMutation, useQueryClient } from "@tanstack/react-query";

import apiClient from "@/client";
import { ApprovalCard } from "@/components/assistant/approval-card";
import { Button } from "@/components/ui/button";
import { CreditsAmount } from "@/components/ui/credits";
import { Icon } from "@/components/ui/icons";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { invalidateExperiment } from "@/hooks/use-experiments";
import { notify } from "@/lib/notify";
import type { ExperimentDetail, Proposal } from "@/openapi";

const value = (raw: unknown) =>
  raw === null || raw === undefined
    ? "nothing"
    : typeof raw === "string"
      ? raw
      : JSON.stringify(raw);

/** The agent's change to settings a person chose: nothing changes until they approve it.
 *  Denying it with a reason sends the reason to the agent. */
export function ProposalCards({
  detail,
  onDenied,
}: {
  detail: ExperimentDetail;
  onDenied: (message: string) => void;
}) {
  const qc = useQueryClient();
  const decide = useMutation({
    mutationFn: ({ proposal, apply }: { proposal: Proposal; apply: boolean; reason: string }) =>
      apiClient.experiments.experimentsProposalsCreate({
        id: detail.id,
        proposalDecisionRequest: { apply },
        sequence: String(proposal.sequence),
      }),
    onError: (error) => notify.error(error, "The proposal could not be resolved"),
    onSettled: () => invalidateExperiment(qc, detail.id),
    onSuccess: (_, { apply, proposal, reason }) => {
      if (apply || !reason) return;
      const titles = [...new Set(proposal.changes.map((change) => change.title))].join(", ");
      onDenied(`I denied your proposed change to ${titles}. ${reason}`);
    },
  });
  if (!detail.proposals.length) return null;
  return (
    <div className="pointer-events-none absolute inset-x-0 top-3 z-10 flex flex-col items-center gap-2 px-14">
      {detail.proposals.map((proposal) => (
        <div className="pointer-events-auto flex w-full justify-center" key={proposal.sequence}>
          <ApprovalCard
            detail="The agent proposes a change to settings you chose."
            disabled={decide.isPending}
            fields={proposal.changes.map((change) => ({
              label: `${change.title} · ${change.key}`,
              value: `${change.beforeLabel ?? value(change.before)} → ${change.afterLabel ?? value(change.after)}`,
            }))}
            icon={<Icon.settings aria-hidden className="size-3.5" />}
            onDecide={(apply, reason) => decide.mutateAsync({ apply, proposal, reason })}
            title="Change settings"
          />
        </div>
      ))}
    </div>
  );
}

/** What the ledger charged to the experiment, the costs charged to its project instead, and
 *  the agent's notes. */
export function NotesAndSpend({ detail }: { detail: ExperimentDetail }) {
  const { notAttributed, spentCredits } = detail.spend;
  return (
    <Popover>
      <PopoverTrigger asChild>
        <Button aria-label="Notes and spend" size="icon-sm" variant="outline">
          <Icon.file />
        </Button>
      </PopoverTrigger>
      <PopoverContent
        align="end"
        className="flex max-h-[70vh] w-96 flex-col gap-3 overflow-y-auto p-3 text-xs"
      >
        <section className="space-y-1">
          <p className="font-medium">Spend</p>
          <p className="tabular-nums">
            <CreditsAmount usd={spentCredits / 100} /> charged
          </p>
          {notAttributed.length > 0 && (
            <p className="text-muted-foreground">
              Charged to the project: {notAttributed.join(", ")}
            </p>
          )}
        </section>
        <section className="space-y-1">
          <p className="font-medium">Agent notes</p>
          {detail.notes ? (
            <p className="whitespace-pre-wrap text-muted-foreground">{detail.notes}</p>
          ) : (
            <p className="text-muted-foreground">None</p>
          )}
        </section>
      </PopoverContent>
    </Popover>
  );
}
