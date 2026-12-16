import { Link } from "@tanstack/react-router";

import type { ActivityAsset } from "@/openapi";

const rowLinkClass =
  "block truncate font-medium text-foreground outline-none after:absolute after:inset-0";

export function ActivityAssetLink({
  asset,
  projectId,
  onClick,
}: {
  asset: ActivityAsset;
  projectId: string;
  onClick?: () => void;
}) {
  if (asset.kind === "training_job")
    return (
      <Link
        className={rowLinkClass}
        onClick={onClick}
        search={{ groupId: asset.id, jobId: asset.id, projectId }}
        to="/training"
      >
        {asset.label}
      </Link>
    );
  if (asset.kind === "dataset")
    return (
      <Link
        className={rowLinkClass}
        onClick={onClick}
        params={{ datasetId: asset.id }}
        search={{ projectId }}
        to="/datasets/$datasetId"
      >
        {asset.label}
      </Link>
    );
  if (asset.kind === "capability")
    return (
      <Link
        className={rowLinkClass}
        onClick={onClick}
        params={{ capabilityId: asset.id }}
        search={{ projectId }}
        to="/capabilities/$capabilityId"
      >
        {asset.label}
      </Link>
    );
  return (
    <Link
      className={rowLinkClass}
      onClick={onClick}
      search={{ projectId, view: "sets" }}
      to="/evaluations"
    >
      {asset.label}
    </Link>
  );
}

export function ActivityTaskLink({
  kind,
  id,
  projectId,
  onClick,
}: {
  kind: string;
  id: string;
  projectId: string;
  onClick?: () => void;
}) {
  if (kind === "agent_chat" || kind === "bot")
    return (
      <Link
        className={rowLinkClass}
        onClick={onClick}
        search={{ projectId, ...(kind === "agent_chat" ? { chat: id } : { bot: id }) }}
        to={kind === "agent_chat" ? "/" : "/bots"}
      >
        Agent task
      </Link>
    );
  if (kind === "dataset_run")
    return (
      <Link
        className={rowLinkClass}
        onClick={onClick}
        params={{ datasetId: id }}
        search={{ projectId }}
        to="/datasets/$datasetId"
      >
        Source import
      </Link>
    );
  if (kind === "finetune_job")
    return (
      <Link
        className={rowLinkClass}
        onClick={onClick}
        search={{ groupId: id, jobId: id, projectId }}
        to="/training"
      >
        Training task
      </Link>
    );
  if (kind === "eval_run")
    return (
      <Link
        className={rowLinkClass}
        onClick={onClick}
        params={{ runId: id }}
        search={{ projectId }}
        to="/evaluations/runs/$runId"
      >
        Evaluation task
      </Link>
    );
  return null;
}
