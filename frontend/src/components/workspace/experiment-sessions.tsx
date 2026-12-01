import { useState } from "react";

import { Link, useNavigate, useRouterState } from "@tanstack/react-router";

import { Button } from "@/components/ui/button";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Icon } from "@/components/ui/icons";
import { Input } from "@/components/ui/input";
import { Spinner } from "@/components/ui/spinner";
import { useAuthContext } from "@/contexts/auth-context";
import { useDebouncedValue } from "@/hooks/use-debounced-value";
import {
  useDeleteExperimentMutation,
  useExperimentsQuery,
  useRenameExperimentMutation,
} from "@/hooks/use-experiments";
import { usePersistedState } from "@/hooks/use-persisted-state";
import { errorMessage } from "@/lib/notify";
import { cn } from "@/lib/utils";
import { newWorkspaceTab } from "@/lib/workspace-navigation";
import type { Experiment } from "@/openapi";

const DAY = 24 * 60 * 60 * 1000;

function groupOf(experiment: Experiment, now: number) {
  const start = new Date(now).setHours(0, 0, 0, 0);
  const at = Math.max(
    new Date(experiment.updatedAt).getTime(),
    experiment.lastRun ? new Date(experiment.lastRun.createdAt).getTime() : 0
  );
  if (at >= start) return "Today";
  if (at >= start - DAY) return "Yesterday";
  if (at >= start - 7 * DAY) return "Previous 7 days";
  if (at >= start - 30 * DAY) return "Previous 30 days";
  return "Older";
}
const GROUPS = ["Pinned", "Today", "Yesterday", "Previous 7 days", "Previous 30 days", "Older"];

/** The sidebar's experiment history: search, pin, rename, open in a new tab, delete. */
export function ExperimentSessions({ projectId, onNew }: { projectId: string; onNew: () => void }) {
  const { user } = useAuthContext();
  const navigate = useNavigate();
  const pathname = useRouterState({ select: (s) => s.location.pathname });
  const [search, setSearch] = useState("");
  const query = useExperimentsQuery(projectId, useDebouncedValue(search.trim(), 200));
  const [pins, setPins] = usePersistedState<string[]>(
    `experiment-pins:${user?.id ?? "guest"}:${projectId}`,
    []
  );
  const [renaming, setRenaming] = useState<{ id: string; name: string } | null>(null);
  const [deleting, setDeleting] = useState<Experiment | null>(null);
  const rename = useRenameExperimentMutation();
  const remove = useDeleteExperimentMutation();
  const experiments = query.data?.pages.flat() ?? [];
  const now = Date.now();
  const grouped = GROUPS.map((group) => ({
    group,
    items: experiments.filter((item) =>
      group === "Pinned"
        ? pins.includes(item.id)
        : !pins.includes(item.id) && groupOf(item, now) === group
    ),
  })).filter((entry) => entry.items.length);
  const open = (experiment: Experiment, newTab = false) =>
    void navigate({
      params: { experimentId: experiment.id },
      search: {
        projectId,
        workspaceTab: newTab ? newWorkspaceTab("/experiments") : `/experiments:${experiment.id}`,
      },
      to: "/experiments/$experimentId",
    });
  return (
    <nav aria-label="Experiment history" className="flex min-h-0 flex-col gap-2 px-0.5">
      <div className="flex items-center gap-1">
        <Input
          aria-label="Search experiments"
          onChange={(event) => setSearch(event.target.value)}
          placeholder="Search"
          size="sm"
          value={search}
        />
        <Button aria-label="New experiment" onClick={onNew} size="icon-sm" variant="ghost">
          <Icon.edit />
        </Button>
      </div>
      {query.isError && (
        <Button onClick={() => void query.refetch()} size="sm" variant="secondary">
          Retry loading experiments
        </Button>
      )}
      {query.isPending ? (
        <p className="px-2 text-xs text-muted-foreground">Loading experiments…</p>
      ) : !query.data ? null : !experiments.length ? (
        <p className="px-2 text-xs text-muted-foreground">
          {search ? "No matching experiments" : "No experiments yet"}
        </p>
      ) : (
        grouped.map(({ group, items }) => (
          <section aria-label={group} className="space-y-0.5" key={group}>
            <h3 className="px-2 pt-2 text-xs text-muted-foreground">{group}</h3>
            <ul>
              {items.map((experiment) => {
                const here = pathname === `/experiments/${experiment.id}`;
                return (
                  <li
                    className={cn(
                      "group/row flex h-8 items-center gap-1 rounded-sm pr-0.5 hover:bg-sidebar-accent",
                      here && "bg-sidebar-accent"
                    )}
                    key={experiment.id}
                  >
                    {renaming?.id === experiment.id ? (
                      <form
                        className="flex min-w-0 flex-1 items-center gap-0.5 pl-1"
                        onSubmit={(event) => {
                          event.preventDefault();
                          rename.mutate(
                            { id: experiment.id, name: renaming.name },
                            { onSuccess: () => setRenaming(null) }
                          );
                        }}
                      >
                        <Input
                          aria-label="Experiment name"
                          autoFocus
                          className="text-xs"
                          maxLength={255}
                          onChange={(event) =>
                            setRenaming({ ...renaming, name: event.target.value })
                          }
                          onKeyDown={(event) => {
                            if (event.key === "Escape") setRenaming(null);
                          }}
                          size="sm"
                          value={renaming.name}
                        />
                        <Button
                          aria-label="Save name"
                          disabled={!renaming.name.trim()}
                          size="icon-xs"
                          type="submit"
                          variant="ghost"
                        >
                          <Icon.success />
                        </Button>
                        <Button
                          aria-label="Cancel rename"
                          onClick={() => setRenaming(null)}
                          size="icon-xs"
                          variant="ghost"
                        >
                          <Icon.close />
                        </Button>
                      </form>
                    ) : (
                      <>
                        <Link
                          aria-current={here ? "page" : undefined}
                          className="flex min-w-0 flex-1 items-center gap-2 truncate px-2 text-sm outline-none focus-visible:ring-2 focus-visible:ring-ring"
                          params={{ experimentId: experiment.id }}
                          search={{ projectId, workspaceTab: `/experiments:${experiment.id}` }}
                          title={experiment.name}
                          to="/experiments/$experimentId"
                        >
                          <span className="min-w-0 flex-1 truncate">{experiment.name}</span>
                          {experiment.running && (
                            <span aria-label="Running" className="inline-flex" role="img">
                              <Spinner size="sm" />
                            </span>
                          )}
                        </Link>
                        <DropdownMenu>
                          <DropdownMenuTrigger asChild>
                            <Button
                              aria-label={`${experiment.name} options`}
                              className="opacity-0 group-hover/row:opacity-100 focus-visible:opacity-100 data-[state=open]:opacity-100"
                              size="icon-xs"
                              variant="ghost"
                            >
                              <Icon.menu />
                            </Button>
                          </DropdownMenuTrigger>
                          <DropdownMenuContent align="end">
                            <DropdownMenuItem
                              onSelect={() =>
                                setPins(
                                  pins.includes(experiment.id)
                                    ? pins.filter((id) => id !== experiment.id)
                                    : [...pins, experiment.id]
                                )
                              }
                            >
                              <Icon.pin />
                              {pins.includes(experiment.id) ? "Unpin" : "Pin"}
                            </DropdownMenuItem>
                            <DropdownMenuItem
                              onSelect={() =>
                                setRenaming({ id: experiment.id, name: experiment.name })
                              }
                            >
                              <Icon.edit />
                              Rename
                            </DropdownMenuItem>
                            <DropdownMenuItem onSelect={() => open(experiment, true)}>
                              <Icon.externalLink />
                              Open in new tab
                            </DropdownMenuItem>
                            <DropdownMenuItem
                              className="text-destructive"
                              onSelect={() => setDeleting(experiment)}
                            >
                              <Icon.delete />
                              Delete
                            </DropdownMenuItem>
                          </DropdownMenuContent>
                        </DropdownMenu>
                      </>
                    )}
                  </li>
                );
              })}
            </ul>
          </section>
        ))
      )}
      {query.hasNextPage && (
        <Button
          disabled={query.isFetchingNextPage}
          onClick={() => void query.fetchNextPage()}
          size="sm"
          variant="ghost"
        >
          {query.isFetchingNextPage ? "Loading…" : "Load more"}
        </Button>
      )}
      {rename.error && (
        <p className="px-2 text-xs text-destructive">{errorMessage(rename.error)}</p>
      )}
      <ConfirmDialog
        confirmLabel="Delete"
        description={deleting ? `Delete “${deleting.name}” from experiment history?` : undefined}
        destructive
        onConfirm={async () => {
          if (!deleting) return;
          await remove.mutateAsync(deleting.id);
          if (pathname === `/experiments/${deleting.id}`)
            void navigate({ search: { projectId }, to: "/" });
          setDeleting(null);
        }}
        onOpenChange={(next) => {
          if (!next) setDeleting(null);
        }}
        open={!!deleting}
        title="Delete experiment?"
      />
    </nav>
  );
}
