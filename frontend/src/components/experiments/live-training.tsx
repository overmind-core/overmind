import { useQuery } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";

import api from "@/client";
import { buildTrainLossPoints } from "@/components/finetuning/loss-series";
import { type LossCurveData, useFinetuningJobQuery } from "@/hooks/use-finetuning";
import { parseFinetuningProgress, progressPhaseLabel } from "@/lib/finetuning-progress";
import type { TrainingCampaign } from "@/openapi";

const ENDED = ["succeeded", "failed", "cancelled"];

/** The run a campaign shows: its selected run once it has one, else its newest. */
export function campaignJob(campaign: TrainingCampaign | undefined): string | undefined {
  return campaign?.selectedJob ?? campaign?.trials.at(-1)?.job;
}

/** A Train step's record as it trains: a run, or the run a campaign follows. */
export function LiveTrainingRecord({
  kind,
  id,
  projectId,
}: {
  kind: string;
  id: string;
  projectId: string;
}) {
  const campaign = useQuery({
    enabled: kind === "training_campaign",
    queryFn: () => api.trainingCampaigns.trainingCampaignsRetrieve({ id }),
    queryKey: ["training-campaign", id],
    refetchInterval: (query) => (query.state.data?.completedAt ? false : 5000),
  });
  if (kind !== "training_campaign") return <LiveTraining job={id} />;
  const job = campaignJob(campaign.data);
  const trials = campaign.data?.trials.length ?? 0;
  return (
    <>
      {campaign.data && (
        <p className="pt-2 text-muted-foreground">
          Run {trials} of up to {campaign.data.maxTrials}
          {campaign.data.selectedJob ? " · best run selected" : ""}
          {job && (
            <>
              {" · "}
              <Link
                className="text-foreground underline-offset-2 hover:underline"
                search={{ job, projectId }}
                to="/training"
              >
                Open training run
              </Link>
            </>
          )}
        </p>
      )}
      {job && <LiveTraining job={job} key={job} />}
    </>
  );
}

/** A Train step's run as it trains: the latest train loss, the phase and step N of M, and
 *  the agent's last change. */
export function LiveTraining({ job }: { job: string }) {
  const jobQuery = useFinetuningJobQuery(job);
  const ended = ENDED.includes(jobQuery.data?.status ?? "");
  const curves = useQuery({
    queryFn: () =>
      api.finetuningJobs.finetuningJobsLossCurvesRetrieve({ id: job }) as Promise<LossCurveData>,
    queryKey: ["finetuning-loss-curves", job],
    refetchInterval: ended ? false : 5000,
  });
  const agent = useQuery({
    queryFn: () => api.finetuningJobs.finetuningJobsTrainingAgentRetrieve({ id: job }),
    queryKey: ["training-agent", job],
    refetchInterval: ended ? false : 5000,
  });
  const points = buildTrainLossPoints(
    curves.data ?? { epochs: [], train_loss: [], valid_loss: [] }
  );
  const latest = points.filter((point) => point.train != null).at(-1);
  const progress = parseFinetuningProgress(jobQuery.data?.progress);
  const change = agent.data?.controls.filter((item) => item.author === "agent").at(-1);
  return (
    <div className="space-y-1 pt-2">
      <div className="flex items-baseline gap-2">
        <strong className="text-2xl font-medium tabular-nums">
          {latest?.train == null ? "—" : Number(latest.train.toPrecision(4))}
        </strong>
        <span className="text-muted-foreground">
          Train loss{latest ? ` · Step ${latest.step}` : " · Not measured"}
        </span>
      </div>
      <p className="text-muted-foreground">
        {progressPhaseLabel(progress, jobQuery.data?.status)}
        {progress?.trained_steps != null
          ? ` · Step ${progress.trained_steps}${progress.total_steps != null ? ` / ${progress.total_steps}` : ""}`
          : ""}
      </p>
      {change && (
        <p className="line-clamp-2 text-muted-foreground" title={change.reason}>
          Agent: {change.operation.replaceAll("_", " ")} · {change.state}
        </p>
      )}
    </div>
  );
}
