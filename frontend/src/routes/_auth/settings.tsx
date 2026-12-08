import { useCallback, useEffect, useRef } from "react";

import { createFileRoute } from "@tanstack/react-router";
import { toast } from "sonner";
import * as z from "zod";

import { AgentFeedbackSetting } from "@/components/agent-feedback";
import { AccountBand } from "@/components/billing/account-band";
import { BillingLedgerTable } from "@/components/billing/billing-ledger-table";
import { BudgetAlerts } from "@/components/billing/budget-alerts";
import { SpendBreakdown } from "@/components/billing/spend-breakdown";
import { Icon } from "@/components/ui/icons";
import { PageHeader } from "@/components/ui/page-header";
import { PageShell } from "@/components/ui/page-shell";
import { useCommercialBilling, useConfirmTopUp } from "@/hooks/use-billing-account";
import { errorMessage } from "@/lib/notify";
import { PROSE, TITLE } from "@/lib/typography";
import { retainWorkspaceTab } from "@/lib/workspace-navigation";

const settingsSearchSchema = z.object({
  billing: z.string().optional(),
  projectId: z.string().optional(),
  session_id: z.string().optional(),
});

export const Route = createFileRoute("/_auth/settings")({
  component: SettingsPage,
  search: { middlewares: [retainWorkspaceTab("/settings")] },
  validateSearch: settingsSearchSchema,
});

function SettingsPage() {
  const settingsSearch = Route.useSearch();
  const navigate = Route.useNavigate();
  const { enabled: commercial } = useCommercialBilling();
  const { mutate: confirmTopUp } = useConfirmTopUp();
  const confirmed = useRef<string | null>(null);

  // The webhook grants a payment whose return confirmation failed, so a retry is
  // offered rather than required.
  const confirmReturn = useCallback(
    (sessionId: string) =>
      confirmTopUp(sessionId, {
        onError: (err) =>
          toast.error(errorMessage(err, "Could not confirm the payment"), {
            action: { label: "Retry", onClick: () => confirmReturn(sessionId) },
            id: "topup-confirm",
          }),
        onSuccess: ({ paid }) => {
          toast.success(
            paid ? "Credits added." : "Payment pending. Credits follow when it clears.",
            { id: "topup-confirm" }
          );
        },
      }),
    [confirmTopUp]
  );

  useEffect(() => {
    const { billing, session_id: sessionId } = settingsSearch;
    if (!billing) return;
    navigate({
      replace: true,
      search: (prev) => ({ ...prev, billing: undefined, session_id: undefined }),
    });
    if (billing !== "topup" || !sessionId || confirmed.current === sessionId) return;
    confirmed.current = sessionId;
    confirmReturn(sessionId);
  }, [settingsSearch, navigate, confirmReturn]);

  return (
    <PageShell
      header={
        <PageHeader
          description={commercial ? "Credits and usage." : "Usage across all projects."}
          icon={<Icon.settings aria-hidden className="size-6 shrink-0" />}
          title="Settings"
          variant="workspace"
        />
      }
      variant="scroll"
    >
      <section aria-labelledby="account-heading" className="space-y-6">
        <div className="space-y-4">
          <div>
            <h2 className={TITLE.section} id="account-heading">
              Account
            </h2>
            <p className={`${PROSE} mt-1 text-sm text-muted-foreground`}>
              {commercial
                ? "Credits and usage. Shared across all projects."
                : "Shared across all projects."}
            </p>
          </div>
          <div className="grid items-start gap-4 lg:grid-cols-[minmax(0,2fr)_minmax(300px,1fr)]">
            <SpendBreakdown />
            <div className="space-y-4">
              <AccountBand />
              <BudgetAlerts />
            </div>
          </div>
        </div>
        <BillingLedgerTable />
      </section>
      <section aria-labelledby="privacy-heading" className="mt-10 space-y-4">
        <h2 className={TITLE.section} id="privacy-heading">
          Privacy
        </h2>
        <AgentFeedbackSetting />
      </section>
    </PageShell>
  );
}
