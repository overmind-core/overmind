import { Card } from "@/components/ui/card";
import { LoadingState } from "@/components/ui/spinner";
import { useBillingAccount } from "@/hooks/use-billing-account";
import { CreditTopUp } from "./credit-top-up";

export function AccountBand() {
  const query = useBillingAccount();
  return (
    <Card className="p-5">
      {query.isLoading ? (
        <LoadingState label="Loading credits" />
      ) : query.error ? (
        <p className="text-sm text-destructive" role="alert">
          Could not load billing account.
        </p>
      ) : (
        <CreditTopUp />
      )}
    </Card>
  );
}
