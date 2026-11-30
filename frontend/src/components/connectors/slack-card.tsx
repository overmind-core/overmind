import { useRef, useState } from "react";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";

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
} from "@/components/ui/dialog";
import { Icon } from "@/components/ui/icons";
import { Label } from "@/components/ui/label";
import { Spinner } from "@/components/ui/spinner";
import { Switch } from "@/components/ui/switch";
import { notify } from "@/lib/notify";
import type { PatchedSlackPreferencesRequest } from "@/openapi";

export function SlackCard({
  projectId,
  query,
  connectedOnly,
  onRequireProject,
}: {
  projectId: string;
  query: string;
  connectedOnly: boolean;
  onRequireProject: () => void;
}) {
  const [open, setOpen] = useState(false);
  const qc = useQueryClient();
  const testKey = useRef<string | null>(null);
  const key = ["slack-integration", projectId];
  const status = useQuery({
    enabled: !!projectId,
    queryFn: () => api.slackIntegrations.slackIntegrationsRetrieve({ id: projectId }),
    queryKey: key,
    refetchInterval: open ? 5000 : false,
  });
  const connect = useMutation({
    mutationFn: () => api.slackIntegrations.slackIntegrationsAuthorizeCreate({ id: projectId }),
    onError: (error) => notify.error(error, "Couldn't connect Slack"),
    onSuccess: (result) => {
      window.location.assign(result.url);
    },
  });
  const preferences = useMutation({
    mutationFn: (values: PatchedSlackPreferencesRequest) =>
      api.slackIntegrations.slackIntegrationsPartialUpdate({
        id: projectId,
        patchedSlackPreferencesRequest: values,
      }),
    onError: (error) => notify.error(error, "Couldn't update Slack"),
    onSuccess: (result) => qc.setQueryData(key, result),
  });
  const disconnect = useMutation({
    mutationFn: () => api.slackIntegrations.slackIntegrationsDisconnectCreate({ id: projectId }),
    onError: (error) => notify.error(error, "Couldn't disconnect Slack"),
    onSuccess: (result) => {
      qc.setQueryData(key, result);
      setOpen(false);
    },
  });
  const test = useMutation({
    mutationFn: () => {
      testKey.current ??= crypto.randomUUID();
      return api.slackIntegrations.slackIntegrationsTestCreate({
        id: projectId,
        slackTestRequestRequest: { requestKey: testKey.current },
      });
    },
    onError: (error) => notify.error(error, "Couldn't queue the test message"),
    onSuccess: () => {
      testKey.current = null;
      toast.success("Test message queued");
      void qc.invalidateQueries({ queryKey: key });
    },
  });
  if (
    !"slack notifications channel messages".includes(query.trim().toLowerCase()) ||
    (connectedOnly && !status.data?.connected)
  )
    return null;
  const connected = status.data?.connected;
  return (
    <>
      <Card className="flex min-w-0 flex-col gap-2 bg-wash-subtle p-3 transition-colors duration-200 motion-safe:animate-in motion-safe:fade-in-0 motion-safe:slide-in-from-bottom-2">
        <div className="flex min-w-0 items-center gap-2">
          <img
            alt=""
            className="size-8 shrink-0 object-contain"
            src="https://a.slack-edge.com/80588/marketing/img/icons/icon_slack_hash_colored.png"
          />
          <span className="min-w-0 flex-1 truncate text-sm font-medium">Slack</span>
          <Button
            aria-label={connected ? "Manage Slack" : "Connect Slack"}
            className={connected ? "text-success" : ""}
            disabled={!!projectId && status.isPending}
            onClick={() => (projectId ? setOpen(true) : onRequireProject())}
            size="xs"
            variant="secondary"
          >
            {status.isFetching ? (
              <Spinner size="sm" />
            ) : connected ? (
              <Icon.success />
            ) : (
              <Icon.add />
            )}
            {connected ? "Connected" : "Connect"}
          </Button>
        </div>
        <p className="line-clamp-2 text-xs leading-5 text-muted-foreground">
          Send project notifications to a Slack channel.
        </p>
      </Card>
      <Dialog onOpenChange={setOpen} open={open}>
        <DialogContent size="sm">
          <DialogHeader>
            <DialogTitle>{connected ? "Slack notifications" : "Connect Slack"}</DialogTitle>
          </DialogHeader>
          <DialogBody className="space-y-4">
            {status.isError ? (
              <Alert variant="destructive">
                Could not load Slack connection.{" "}
                <Button onClick={() => void status.refetch()} size="xs" variant="secondary">
                  Retry
                </Button>
              </Alert>
            ) : connected && status.data ? (
              <>
                <div className="text-sm">
                  <p>{status.data.workspaceName}</p>
                  <p className="text-muted-foreground">{status.data.channelName}</p>
                </div>
                {(
                  [
                    { field: "enabled", label: "Send notifications" },
                    { field: "notifyCompleted", label: "Completed tasks" },
                    { field: "notifyFailed", label: "Failed tasks" },
                  ] as const
                ).map((item) => (
                  <div className="flex items-center justify-between gap-3" key={item.field}>
                    <Label htmlFor={`slack-${item.field}`}>{item.label}</Label>
                    <Switch
                      checked={status.data![item.field]}
                      disabled={preferences.isPending}
                      id={`slack-${item.field}`}
                      onCheckedChange={(value) => preferences.mutate({ [item.field]: value })}
                    />
                  </div>
                ))}
                {status.data.deliveryError && (
                  <Alert variant="destructive">{status.data.deliveryError}</Alert>
                )}
                {status.data.lastSentAt && (
                  <p className="text-xs text-muted-foreground">
                    Last sent <DateTime value={status.data.lastSentAt} />
                  </p>
                )}
                <div className="flex flex-wrap gap-2 border-t border-border/70 pt-3">
                  <Button
                    disabled={test.isPending || !status.data.enabled}
                    onClick={() => test.mutate()}
                    size="sm"
                    variant="secondary"
                  >
                    Send test message
                  </Button>
                  <Button
                    disabled={connect.isPending || !status.data.configured}
                    onClick={() => connect.mutate()}
                    size="sm"
                    variant="secondary"
                  >
                    Change channel
                  </Button>
                  <ConfirmDialog
                    confirmLabel="Disconnect"
                    description="Stops project notifications and removes the saved Slack connection."
                    destructive
                    isPending={disconnect.isPending}
                    onConfirm={async () => {
                      await disconnect.mutateAsync();
                    }}
                    title="Disconnect Slack?"
                    trigger={
                      <Button size="sm" variant="secondary">
                        Disconnect
                      </Button>
                    }
                  />
                </div>
              </>
            ) : (
              <>
                <p className="text-sm text-muted-foreground">
                  Choose a workspace and channel in Slack. Overmind can post notifications but
                  cannot read your messages.
                </p>
                {status.data && !status.data.configured && (
                  <Alert>Slack app setup is not complete on this server.</Alert>
                )}
                <Button
                  disabled={!status.data?.configured || connect.isPending}
                  onClick={() => connect.mutate()}
                >
                  {connect.isPending ? <Spinner size="sm" /> : <Icon.externalLink />}Continue to
                  Slack
                </Button>
              </>
            )}
          </DialogBody>
        </DialogContent>
      </Dialog>
    </>
  );
}
