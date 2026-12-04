import { useQuery } from "@tanstack/react-query";

import api from "@/client";
import { record } from "./training-history-data";

export function useTrainingCampaign(campaign: string) {
  return useQuery({
    queryFn: ({ signal }) =>
      api.trainingCampaigns.trainingCampaignsRetrieve({ id: campaign }, { signal }),
    queryKey: ["training-campaign", campaign],
    refetchInterval: (query) => (query.state.data?.completedAt ? false : 5000),
  });
}

export function trainingJob(campaign: Record<string, unknown> | undefined, fallback: string) {
  const trials = Array.isArray(campaign?.trials) ? campaign.trials.map(record) : [];
  const trial = trials.find((trial) => trial.id === campaign?.selected_trial) ?? trials.at(-1);
  return typeof trial?.job === "string" ? trial.job : fallback;
}
