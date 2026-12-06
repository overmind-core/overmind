import { useFinetuningJobQuery } from "@/hooks/use-finetuning";
import { FactChips } from "./asset-chip";
import { useTrainingCampaign } from "./training-campaign";

/** The recipe a campaign's run trained with, and why the campaign chose it. */
export function TrainingRecipe({ campaign, job }: { campaign: string; job: string }) {
  const owner = useTrainingCampaign(campaign);
  const run = useFinetuningJobQuery(job);
  if (run.isPending)
    return <p className="text-xs text-muted-foreground">Loading executed recipe…</p>;
  const trial = owner.data?.trials.find((item) => item.job === job);
  const recipe = (run.data?.hyperparameters ?? {}) as Record<string, unknown>;
  const fields = [
    ["Epochs", recipe.n_epochs],
    ["Learning rate", recipe.learning_rate],
    ["Batch size", recipe.batch_size],
    ["Context", recipe.context_length],
  ].filter(([, value]) => typeof value === "number");
  return (
    <div className="space-y-1">
      {owner.data && trial && (
        <p className="text-xs text-muted-foreground">
          Run {trial.index} of up to {owner.data.maxTrials}
          {owner.data.selectedJob === job ? " · Kept run" : ""}
          {trial.reason ? ` · ${trial.reason}` : ""}
        </p>
      )}
      {fields.length > 0 && (
        <FactChips facts={fields.map(([label, value]) => [String(label), String(value)])} />
      )}
    </div>
  );
}
