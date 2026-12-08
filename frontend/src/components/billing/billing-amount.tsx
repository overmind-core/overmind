import { CreditsAmount } from "@/components/ui/credits";
import { usdToOvermindCreditsWithLabel } from "@/lib/utils";

export const isGpuService = (service: string) =>
  ["finetuning-job", "inference-ft-model", "dedicated-inference"].includes(service);

export const formatBillingAmount = (service: string, usd: number) =>
  isGpuService(service)
    ? new Intl.NumberFormat("en-US", {
        currency: "USD",
        maximumFractionDigits: usd !== 0 && Math.abs(usd) < 0.01 ? 7 : 2,
        minimumFractionDigits: 2,
        style: "currency",
      }).format(usd)
    : usdToOvermindCreditsWithLabel(usd);

export function BillingAmount({ service, usd }: { service: string; usd: number }) {
  return isGpuService(service) ? (
    <span className="tabular-nums" title="USD">
      {formatBillingAmount(service, usd)}
    </span>
  ) : (
    <CreditsAmount usd={usd} />
  );
}
