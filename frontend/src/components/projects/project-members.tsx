import { useState } from "react";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useNavigate } from "@tanstack/react-router";
import { motion, useReducedMotion } from "motion/react";

import api from "@/client";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { DateTime } from "@/components/ui/datetime";
import {
  Dialog,
  DialogBody,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Icon } from "@/components/ui/icons";
import { Input } from "@/components/ui/input";
import { LoadingState } from "@/components/ui/spinner";
import { useOnboardingStatus, useProjectQuery } from "@/hooks/use-query";
import { ApiError } from "@/lib/api-error";
import { localStore } from "@/lib/storage";
import { InviteMembers } from "./invite-members";

async function allPages<T>(
  load: (page: number) => Promise<{ results: T[]; count: number; next?: string | null }>
) {
  const first = await load(1);
  const results = [...first.results];
  let page = 2;
  let next = first.next;
  while (next) {
    const result = await load(page++);
    results.push(...result.results);
    next = result.next;
  }
  return { ...first, results };
}

export function ProjectMembers({ projectId }: { projectId: string }) {
  const client = useQueryClient();
  const navigate = useNavigate();
  const reduce = useReducedMotion();
  const { data: project } = useProjectQuery(projectId);
  const { data: me } = useOnboardingStatus();
  const [search, setSearch] = useState("");
  const [target, setTarget] = useState<{
    id: string;
    email: string;
    kind: "member" | "invite" | "self";
  } | null>(null);
  const members = useQuery({
    queryFn: () =>
      allPages((page) => api.projects.projectsMembershipsList({ page, pageSize: 100, projectId })),
    queryKey: ["project-members", projectId],
  });
  const invites = useQuery({
    queryFn: () =>
      allPages((page) => api.projects.projectsInvitesList({ page, pageSize: 100, projectId })),
    queryKey: ["project-invites", projectId],
  });
  const refresh = () =>
    Promise.all([
      client.invalidateQueries({ queryKey: ["project-members", projectId] }),
      client.invalidateQueries({ queryKey: ["project-invites", projectId] }),
      client.invalidateQueries({ queryKey: ["projects"] }),
      client.invalidateQueries({ queryKey: ["project", projectId] }),
    ]);
  async function invite(email: string) {
    try {
      await api.projects.projectsMembershipsCreate({
        projectId,
        projectMembershipCreateRequest: { email },
      });
    } catch (error) {
      if (
        !(error instanceof ApiError) ||
        !(error.code === "user_not_found" || error.message.toLowerCase().includes("no user found"))
      )
        throw error;
      await api.projects.projectsInvitesCreate({
        projectId,
        projectInviteCreateRequest: { email },
      });
    }
    await refresh();
  }
  const remove = useMutation({
    mutationFn: async () => {
      if (!target) return;
      if (target.kind === "invite")
        await api.projects.projectsInvitesDestroy({ id: target.id, projectId });
      else await api.projects.projectsMembershipsDestroy({ id: target.id, projectId });
      if (target.kind === "self") {
        if (localStore.get("__selectedProject") === projectId)
          localStore.remove("__selectedProject");
        client.removeQueries({ queryKey: ["project-members", projectId] });
        client.removeQueries({ queryKey: ["project-invites", projectId] });
        client.removeQueries({ queryKey: ["project", projectId] });
        await navigate({ search: { projectId: undefined }, to: "/projects" });
        await client.invalidateQueries({ queryKey: ["projects"] });
      } else await refresh();
    },
  });
  const rows = [
    ...(members.data?.results ?? []).map((member) => ({
      date: member.createdAt,
      email: member.userEmail ?? `User ${member.user}`,
      id: member.id,
      kind: "member" as const,
      owner: member.user === project?.owner,
      self: member.user === me?.id,
    })),
    ...(invites.data?.results ?? []).map((invite) => ({
      date: invite.createdAt,
      email: invite.email,
      id: invite.id,
      kind: "invite" as const,
      owner: false,
      self: false,
    })),
  ];
  const shown = rows.filter((row) => row.email.toLowerCase().includes(search.toLowerCase()));
  const self = rows.find((row) => row.self);
  const owner = project?.owner === me?.id;
  return (
    <div className="space-y-4">
      <div className="min-w-0 space-y-4">
        <Card className="min-w-0 p-4">
          <header className="mb-3 flex flex-wrap items-center gap-3">
            <h2 className="mr-auto text-base" id="members-heading">
              Members <span className="text-muted-foreground">{members.data?.count}</span>
            </h2>
            <Input
              aria-label="Search members"
              className="w-44"
              onChange={(event) => setSearch(event.target.value)}
              placeholder="Search members"
              size="sm"
              value={search}
            />
            <Dialog>
              <DialogTrigger asChild>
                <Button size="sm">Invite</Button>
              </DialogTrigger>
              <DialogContent
                aria-describedby={undefined}
                onOpenAutoFocus={(event) => {
                  event.preventDefault();
                  document.getElementById("add-user-email")?.focus();
                }}
              >
                <DialogHeader>
                  <DialogTitle>Invite people</DialogTitle>
                </DialogHeader>
                <DialogBody>
                  <InviteMembers existing={rows.map((row) => row.email)} onInvite={invite} />
                </DialogBody>
              </DialogContent>
            </Dialog>
          </header>
          {members.isLoading || invites.isLoading ? (
            <LoadingState label="Loading members" />
          ) : members.error || invites.error ? (
            <Alert variant="destructive">
              Could not load project access.{" "}
              <Button onClick={() => void refresh()} variant="secondary">
                Retry
              </Button>
            </Alert>
          ) : (
            <ul className="divide-y divide-border/60">
              {shown.map((row) => (
                <motion.li className="flex items-center gap-3 py-3" key={row.id} layout={!reduce}>
                  <span
                    aria-hidden
                    className="flex size-8 shrink-0 items-center justify-center rounded-md bg-muted text-sm"
                  >
                    {row.kind === "invite" ? (
                      <Icon.addUser className="size-4" />
                    ) : (
                      row.email.slice(0, 2).toUpperCase()
                    )}
                  </span>
                  <div className="min-w-0 flex-1">
                    <p className="truncate text-sm">
                      {row.email} {row.self && <span className="text-muted-foreground">· You</span>}
                    </p>
                    <p className="text-xs text-muted-foreground">
                      {row.kind === "invite" ? "Awaiting sign-in" : "Joined"} ·{" "}
                      <DateTime value={row.date} />
                    </p>
                  </div>
                  {row.owner ? (
                    <span className="px-2 text-sm text-muted-foreground">Owner</span>
                  ) : (
                    <DropdownMenu>
                      <DropdownMenuTrigger asChild>
                        <Button size="sm" variant="secondary">
                          {row.kind === "invite" ? "Invited" : "Member"}
                          <Icon.chevronDown />
                        </Button>
                      </DropdownMenuTrigger>
                      <DropdownMenuContent align="end">
                        <DropdownMenuItem
                          onSelect={() => setTarget({ ...row, kind: row.self ? "self" : row.kind })}
                          variant="destructive"
                        >
                          {row.self
                            ? "Leave project"
                            : row.kind === "invite"
                              ? "Revoke invitation"
                              : "Remove member"}
                        </DropdownMenuItem>
                      </DropdownMenuContent>
                    </DropdownMenu>
                  )}
                </motion.li>
              ))}
            </ul>
          )}
          {!members.isLoading && !members.error && !shown.length && (
            <p className="py-6 text-center text-sm text-muted-foreground">
              No matching members or invitations.
            </p>
          )}
        </Card>
        <Card className="flex flex-wrap items-center gap-4 p-4">
          <div className="min-w-0 flex-1">
            <p className="text-sm">Leave {project?.name}</p>
            <p className="mt-1 text-xs text-muted-foreground">
              {owner
                ? "You own and fund this project. Owners cannot leave."
                : "You will lose access to its datasets, models and runs. Other members keep access."}
            </p>
          </div>
          <Button
            disabled={owner || !self}
            onClick={() => self && setTarget({ ...self, kind: "self" })}
            size="sm"
            variant="secondary"
          >
            Leave project
          </Button>
        </Card>
      </div>
      {target && (
        <ConfirmDialog
          confirmLabel={
            target.kind === "self"
              ? "Leave project"
              : target.kind === "invite"
                ? "Revoke invitation"
                : "Remove member"
          }
          description={
            target.kind === "self"
              ? "You will need another member to invite you back."
              : `${target.email} will no longer have access to this project.`
          }
          destructive
          error={remove.error}
          isPending={remove.isPending}
          keepOpenOnError
          onConfirm={() => remove.mutateAsync()}
          onOpenChange={(open) => {
            if (!open) setTarget(null);
          }}
          open
          title={
            target.kind === "self"
              ? "Leave project?"
              : target.kind === "invite"
                ? "Revoke invitation?"
                : "Remove member?"
          }
        />
      )}
    </div>
  );
}
