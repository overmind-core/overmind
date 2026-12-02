import { useMutation } from "@tanstack/react-query";
import { Link, useNavigate } from "@tanstack/react-router";

import apiClient from "@/client";
import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import { activeCellOf, datasetDisplayName } from "@/hooks/use-datasets";
import { useGuestGate } from "@/hooks/use-guest-gate";
import { notify } from "@/lib/notify";
import type { Dataset, ExperimentLink } from "@/openapi";

function ExperimentName({ link, projectId }: { link: ExperimentLink; projectId: string }) {
  return (
    <Link
      className="truncate text-foreground underline-offset-2 hover:underline"
      params={{ experimentId: link.experiment }}
      search={{ projectId }}
      to="/experiments/$experimentId"
    >
      {link.name}
    </Link>
  );
}

/** Where the dataset came from and where it is used; work on it starts an experiment. */
export function DatasetLinks({ dataset, projectId }: { dataset: Dataset; projectId: string }) {
  const navigate = useNavigate();
  const guard = useGuestGate();
  const active = activeCellOf(dataset);
  const start = useMutation({
    mutationFn: () =>
      apiClient.experiments.experimentsCreate({
        experimentCreateRequest: {
          cells: [active!.id],
          name: `Work on ${datasetDisplayName(dataset)}`,
          project: projectId,
          requestKey: crypto.randomUUID(),
        },
      }),
    onError: (error) => notify.error(error, "The experiment could not be started"),
    onSuccess: (experiment) =>
      void navigate({
        params: { experimentId: experiment.id },
        search: { projectId },
        to: "/experiments/$experimentId",
      }),
  });
  return (
    <div className="pointer-events-none absolute inset-x-0 bottom-4 z-10 flex justify-center px-4">
      <div className="pointer-events-auto flex min-w-0 max-w-full flex-wrap items-center gap-x-4 gap-y-1 rounded-md border border-border bg-card px-3 py-2 text-xs text-muted-foreground">
        {dataset.madeBy && (
          <span className="flex min-w-0 items-center gap-1.5">
            Made by
            <ExperimentName link={dataset.madeBy} projectId={projectId} />
          </span>
        )}
        {dataset.usedIn.length > 0 && (
          <span className="flex min-w-0 items-center gap-1.5">
            Used in
            {dataset.usedIn.slice(0, 3).map((link) => (
              <ExperimentName key={link.experiment} link={link} projectId={projectId} />
            ))}
            {dataset.usedIn.length > 3 && <span>+{dataset.usedIn.length - 3}</span>}
          </span>
        )}
        <Button
          disabled={!active || start.isPending}
          onClick={guard(() => start.mutate())}
          size="xs"
          title={active ? undefined : "This dataset has no ready version."}
        >
          <Icon.ai />
          Work on this dataset
        </Button>
      </div>
    </div>
  );
}
