import { useRef } from "react";

import { useMutation } from "@tanstack/react-query";
import { Link, useNavigate } from "@tanstack/react-router";

import apiClient from "@/client";
import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { activeCellOf, datasetDisplayName } from "@/hooks/use-datasets";
import { useGuestGate } from "@/hooks/use-guest-gate";
import { notify } from "@/lib/notify";
import type { Dataset, ExperimentLink } from "@/openapi";

function ExperimentName({ link, projectId }: { link: ExperimentLink; projectId: string }) {
  return (
    <Link
      className="block truncate text-foreground underline-offset-2 hover:underline"
      params={{ experimentId: link.experiment }}
      search={{ projectId }}
      to="/experiments/$experimentId"
    >
      {link.name}
    </Link>
  );
}

/** The experiments that made and use the dataset; work on it starts an experiment. */
export function DatasetLinks({ dataset, projectId }: { dataset: Dataset; projectId: string }) {
  const navigate = useNavigate();
  const guard = useGuestGate();
  const active = activeCellOf(dataset);
  // One key per start: a retry after a lost response returns the same experiment.
  const requestKey = useRef(crypto.randomUUID());
  const start = useMutation({
    mutationFn: () =>
      apiClient.experiments.experimentsCreate({
        experimentCreateRequest: {
          cells: [active!.id],
          name: `Work on ${datasetDisplayName(dataset)}`,
          project: projectId,
          requestKey: requestKey.current,
        },
      }),
    onError: (error) => notify.error(error, "The experiment could not be started"),
    onSuccess: (experiment) => {
      requestKey.current = crypto.randomUUID();
      void navigate({
        params: { experimentId: experiment.id },
        search: { projectId },
        to: "/experiments/$experimentId",
      });
    },
  });
  const links = (dataset.madeBy ? 1 : 0) + dataset.usedIn.length;
  return (
    // Beside "Prepare with coding agent": the same work, by the platform's agent.
    <>
      {links > 0 && (
        <Popover>
          <PopoverTrigger asChild>
            <Button size="sm" variant="outline">
              <Icon.history />
              Experiments
              <span className="tabular-nums text-muted-foreground">{links}</span>
            </Button>
          </PopoverTrigger>
          <PopoverContent align="end" className="w-72 space-y-3 p-3 text-sm">
            {dataset.madeBy && (
              <div className="space-y-1">
                <p className="text-xs text-muted-foreground">Made by</p>
                <ExperimentName link={dataset.madeBy} projectId={projectId} />
              </div>
            )}
            {dataset.usedIn.length > 0 && (
              <div className="space-y-1">
                <p className="text-xs text-muted-foreground">Used in</p>
                <ul className="space-y-1">
                  {dataset.usedIn.map((link) => (
                    <li className="flex min-w-0" key={link.experiment}>
                      <ExperimentName link={link} projectId={projectId} />
                    </li>
                  ))}
                </ul>
              </div>
            )}
          </PopoverContent>
        </Popover>
      )}
      <Button
        disabled={!active || start.isPending}
        onClick={guard(() => start.mutate())}
        size="sm"
        title={active ? undefined : "This dataset has no ready version."}
      >
        <Icon.ai />
        Work on this dataset
      </Button>
    </>
  );
}
