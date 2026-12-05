import { useQuery } from "@tanstack/react-query";

import api from "@/client";
import type { TrainingCampaign } from "@/openapi";

export function useTrainingCampaign(campaign: string) {
  return useQuery({
    queryFn: ({ signal }) =>
      api.trainingCampaigns.trainingCampaignsRetrieve({ id: campaign }, { signal }),
    queryKey: ["training-campaign", campaign],
    refetchInterval: (query) => (query.state.data?.completedAt ? false : 5000),
  });
}

/** The run a campaign shows: its kept run once it has one, else its newest. */
export function trainingJob(campaign: TrainingCampaign | undefined, fallback: string) {
  return campaign?.selectedJob ?? campaign?.trials.at(-1)?.job ?? fallback;
}
