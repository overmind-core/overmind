import { Link } from "@tanstack/react-router";

import type { ActivityAsset } from "@/openapi";

const className =
  "block truncate font-medium text-foreground outline-none after:absolute after:inset-0";

interface LinkProps {
  id: string;
  projectId: string;
  onClick?: () => void;
}

const toTraining = ({ id, projectId, onClick }: LinkProps, label: string) => (
  <Link
    className={className}
    onClick={onClick}
    search={{ groupId: id, jobId: id, projectId }}
    to="/training"
  >
    {label}
  </Link>
);

const toDataset = ({ id, projectId, onClick }: LinkProps, label: string) => (
  <Link
    className={className}
    onClick={onClick}
    params={{ datasetId: id }}
    search={{ projectId }}
    to="/datasets/$datasetId"
  >
    {label}
  </Link>
);

export function ActivityAssetLink({
  asset,
  ...props
}: Omit<LinkProps, "id"> & { asset: ActivityAsset }) {
  const link = { ...props, id: asset.id };
  if (asset.kind === "training_job") return toTraining(link, asset.label);
  if (asset.kind === "dataset") return toDataset(link, asset.label);
  if (asset.kind === "experiment")
    return (
      <Link
        className={className}
        onClick={props.onClick}
        params={{ experimentId: asset.id }}
        search={{ projectId: props.projectId }}
        to="/experiments/$experimentId"
      >
        {asset.label}
      </Link>
    );
  if (asset.kind === "capability")
    return (
      <Link
        className={className}
        onClick={props.onClick}
        params={{ capabilityId: asset.id }}
        search={{ projectId: props.projectId }}
        to="/capabilities/$capabilityId"
      >
        {asset.label}
      </Link>
    );
  return (
    <Link
      className={className}
      onClick={props.onClick}
      search={{ projectId: props.projectId, view: "online" }}
      to="/evaluations"
    >
      {asset.label}
    </Link>
  );
}

export function ActivityTaskLink({ kind, ...props }: LinkProps & { kind: string }) {
  if (kind === "dataset_run") return toDataset(props, "Source import");
  if (kind === "finetune_job") return toTraining(props, "Training task");
  if (kind !== "eval_run") return null;
  return (
    <Link
      className={className}
      onClick={props.onClick}
      params={{ runId: props.id }}
      search={{ projectId: props.projectId }}
      to="/evaluations/runs/$runId"
    >
      Evaluation task
    </Link>
  );
}
