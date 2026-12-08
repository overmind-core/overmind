import type { ReactNode } from "react";

import {
  activationPending,
  ModelActivationStatus,
} from "@/components/finetuning/model-activation-status";
import {
  LiveModelBadge,
  SetActiveModelButton,
} from "@/components/finetuning/set-active-model-button";
import { Skeleton } from "@/components/ui/skeleton";
import { useDeployedModelQuery, useDeployedModelsQuery } from "@/hooks/use-inference";
import { useCapabilityDetailQuery } from "@/hooks/use-query";
import type { DeployedModel, FinetuningJobList } from "@/openapi";

export function ModelLiveAction({
  capabilityId,
  children,
  jobs,
  model,
  projectId,
  promote = false,
}: {
  capabilityId: string | null | undefined;
  children?: ReactNode;
  jobs: FinetuningJobList[];
  /** Passed by the model detail page, which already holds it. */
  model?: DeployedModel;
  projectId: string;
  /** Primary face — only the model detail page, where a 404ing alias is the
      page's most important action. */
  promote?: boolean;
}) {
  const capabilityQuery = useCapabilityDetailQuery(capabilityId ?? "");
  // Same key as the capability's Models tab, so this shares that cache instead of
  // adding a request.
  const deployedQuery = useDeployedModelsQuery({
    capability: capabilityId || undefined,
    pageSize: 100,
    projectId,
  });

  const capability = capabilityQuery.data;
  const incumbentQuery = useDeployedModelQuery(capability?.activeModel ?? undefined);
  const models = deployedQuery.data?.results ?? [];
  const jobId = jobs[0]?.id;
  const candidate = model ?? (jobId ? models.find((m) => m.finetuningJobId === jobId) : undefined);
  // What the alias answers with today; null when it answers nothing.
  const incumbent =
    incumbentQuery.data ?? models.find((m) => m.id === capability?.activeModel) ?? null;
  const isLive = !!candidate && capability?.activeModel === candidate.id;

  const control = (() => {
    if (!capabilityId) return null;
    if (!capability && capabilityQuery.isPending)
      return <Skeleton className="h-7 w-28 rounded-sm" />;

    if (!candidate && deployedQuery.isPending) return <Skeleton className="h-7 w-24 rounded-sm" />;
    if (isLive) return <LiveModelBadge />;

    return (
      <SetActiveModelButton
        activating={activationPending(capability) || (!!capability?.activeModel && !incumbent)}
        candidate={candidate}
        capabilityId={capabilityId}
        incumbent={incumbent}
        promote={promote && !incumbent}
      />
    );
  })();

  if (!children && !control && !capability) return null;

  return (
    <div className="ml-auto flex w-fit min-w-0 max-w-full flex-col gap-3">
      <div className="flex flex-wrap items-center justify-end gap-2">
        {children}
        {control}
      </div>
      {capability ? (
        <div className="[contain:inline-size]">
          <ModelActivationStatus capability={capability} models={models} showTraffic={isLive} />
        </div>
      ) : null}
    </div>
  );
}
