import { Card } from "@/components/ui/card";
import { CreditsAmount } from "@/components/ui/credits";
import { LoadingState } from "@/components/ui/spinner";
import { useBillingAccount, useCommercialBilling } from "@/hooks/use-billing-account";
import { CreditTopUp } from "./credit-top-up";

export function AccountBand() {
  const { enabled } = useCommercialBilling();
  const query = useBillingAccount();
  return (
    <Card className="p-5">
      {query.isLoading ? (
        <LoadingState label="Loading credits" />
      ) : query.error ? (
        <p className="text-sm text-destructive" role="alert">
          Could not load billing account.
        </p>
      ) : enabled ? (
        <CreditTopUp />
      ) : (
        <div className="space-y-3">
          <h2 className="text-base">Recorded usage</h2>
          <p className="text-3xl">
            <CreditsAmount usd={Number(query.data?.creditsSpentUsd ?? 0)} />
          </p>
          <p className="text-xs text-muted-foreground">
            All time · across your projects. Credit purchases are not enabled.
          </p>
        </div>
      )}
    </Card>
  );
}
