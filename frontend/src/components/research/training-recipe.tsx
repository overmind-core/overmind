import { useQuery } from "@tanstack/react-query";

import api from "@/client";
import { Button } from "@/components/ui/button";
import { FactChips } from "./asset-chip";

export function TrainingRecipe({ campaign, job }: { campaign: string; job: string }) {
  const query = useQuery({
    queryFn: () => api.trainingCampaigns.trainingCampaignsRetrieve({ id: campaign }),
    queryKey: ["training-campaign", campaign],
    staleTime: 30_000,
  });
  if (query.isPending)
    return <p className="text-xs text-muted-foreground">Loading executed recipe…</p>;
  if (query.isError)
    return (
      <Button onClick={() => void query.refetch()} size="xs" variant="outline">
        Retry recipe
      </Button>
    );
  const trials = query.data.record.trials as
    | { job: string; accepted_recipe?: Record<string, unknown> }[]
    | undefined;
  const recipe = trials?.find((trial) => trial.job === job)?.accepted_recipe;
  if (!recipe) return null;
  const fields = [
    ["Epochs", recipe.n_epochs],
    ["Learning rate", recipe.learning_rate],
    ["Batch size", recipe.batch_size],
    ["Context", recipe.context_length],
  ].filter(([, value]) => typeof value === "number");
  return <FactChips facts={fields.map(([label, value]) => [String(label), String(value)])} />;
}
