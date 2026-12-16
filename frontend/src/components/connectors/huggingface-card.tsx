import { useEffect, useState } from "react";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useSearch } from "@tanstack/react-router";
import { toast } from "sonner";

import api from "@/client";
import { Alert } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import {
  Dialog,
  DialogBody,
  DialogContent,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Icon } from "@/components/ui/icons";
import { Spinner } from "@/components/ui/spinner";
import { Switch } from "@/components/ui/switch";
import { notify } from "@/lib/notify";
import { sessionStore } from "@/lib/storage";
import { type McpConnection, ProviderEa6Enum } from "@/openapi";

const SEARCH = "hugging face huggingface hub mcp models datasets papers";

export function HuggingFaceCard({
  projectId,
  query,
  connectedOnly,
  onRequireProject,
  compact = false,
}: {
  compact?: boolean;
  projectId: string;
  query: string;
  connectedOnly: boolean;
  onRequireProject: () => void;
}) {
  const [open, setOpen] = useState(false);
  const search = useSearch({ strict: false });
  const qc = useQueryClient();
  const key = ["mcp-connections", projectId];
  useEffect(() => {
    if (search.huggingface === "error") toast.error("Couldn't connect Hugging Face");
  }, [search.huggingface]);
  const status = useQuery({
    enabled: !!projectId,
    queryFn: () => api.mcpConnections.mcpConnectionsRetrieve({ id: projectId }),
    queryKey: key,
  });
  const connection = status.data?.connections.find((item) => item.provider === "huggingface");
  const connect = useMutation({
    mutationFn: () =>
      api.mcpConnections.mcpConnectionsAuthorizeCreate({
        id: projectId,
        mcpAuthorizeRequestRequest: { provider: ProviderEa6Enum.huggingface },
      }),
    onError: (error) => notify.error(error, "Couldn't connect Hugging Face"),
    onSuccess: (result) => {
      if (compact) sessionStore.set("onboarding-integration-return", projectId);
      window.location.assign(result.url);
    },
  });
  const disconnect = useMutation({
    mutationFn: () =>
      api.mcpConnections.mcpConnectionsDisconnectCreate({
        id: projectId,
        mcpDisconnectRequest: { provider: ProviderEa6Enum.huggingface },
      }),
    onError: (error) => notify.error(error, "Couldn't disconnect Hugging Face"),
    onSuccess: (result) => {
      qc.setQueryData(key, (current: { connections: McpConnection[] } | undefined) => ({
        connections: (current?.connections ?? []).map((item) =>
          item.provider === result.provider ? result : item
        ),
      }));
      setOpen(false);
    },
  });
  const setEnabled = useMutation({
    mutationFn: ({ enabled, tool }: { enabled: boolean; tool?: string }) =>
      api.mcpConnections.mcpConnectionsSetEnabledCreate({
        id: projectId,
        mcpSetEnabledRequest: { enabled, provider: ProviderEa6Enum.huggingface, tool },
      }),
    onError: (error) => notify.error(error, "Couldn't update MCP tools"),
    onSuccess: (result) => {
      qc.setQueryData(key, (current: { connections: McpConnection[] } | undefined) => ({
        connections: (current?.connections ?? []).map((item) =>
          item.provider === result.provider ? result : item
        ),
      }));
    },
  });
  if (!SEARCH.includes(query.trim().toLowerCase()) || (connectedOnly && !connection?.connected))
    return null;
  const connected = connection?.connected;
  const activeTools = connection?.enabled
    ? connection.tools.filter((tool) => tool.enabled).length
    : 0;
  return (
    <>
      <Card
        className={
          compact
            ? "border-auth-border bg-auth-panel px-4 py-3"
            : "flex min-w-0 flex-col gap-2 bg-wash-subtle p-3 transition-colors duration-200 motion-safe:animate-in motion-safe:fade-in-0 motion-safe:slide-in-from-bottom-2"
        }
      >
        <div className="flex min-w-0 items-center gap-2">
          <img
            alt=""
            className={
              compact ? "size-6 shrink-0 object-contain" : "size-8 shrink-0 object-contain"
            }
            src="https://huggingface.co/front/assets/huggingface_logo-noborder.svg"
          />
          <span className="min-w-0 flex-1 truncate text-sm font-medium">
            {compact ? (
              <Badge size="chip" variant="secondary">
                Hugging Face
              </Badge>
            ) : (
              "Hugging Face"
            )}
          </span>
          {connected && connection && (
            <span className="shrink-0 text-xs text-muted-foreground">
              {activeTools} of {connection.toolCount.toLocaleString()} tools
            </span>
          )}
          <Button
            aria-controls={compact && connected ? "huggingface-mcp-tools" : undefined}
            aria-expanded={compact && connected ? open : undefined}
            aria-label={
              connected
                ? connection.enabled
                  ? "Manage Hugging Face"
                  : "Enable Hugging Face"
                : "Connect Hugging Face"
            }
            className={connected && connection.enabled ? "text-success" : ""}
            data-connected={compact && connected && connection.enabled ? "true" : undefined}
            disabled={!!projectId && (status.isPending || connect.isPending)}
            onClick={() => {
              if (!projectId) {
                onRequireProject();
                return;
              }
              if (connected) {
                if (!connection.enabled) {
                  setEnabled.mutate({ enabled: true });
                  setOpen(true);
                  return;
                }
                setOpen(compact ? !open : true);
                return;
              }
              connect.mutate();
            }}
            size="xs"
            variant="secondary"
          >
            {status.isFetching || connect.isPending ? (
              <Spinner size="sm" />
            ) : connected ? (
              <Icon.success />
            ) : (
              <Icon.add />
            )}
            {connected ? (connection.enabled ? "Connected" : "Enable") : "Connect"}
            {compact && connected && <Icon.chevronDown className="size-3" />}
          </Button>
        </div>
        {!compact && (
          <p className="line-clamp-2 text-xs leading-5 text-muted-foreground">
            Hub models, datasets and papers for the agent.
          </p>
        )}
        {compact && connected && connection && (
          <div
            aria-hidden={!open}
            className={`grid transition-[grid-template-rows,opacity] duration-200 motion-reduce:transition-none ${open ? "grid-rows-[1fr] opacity-100" : "grid-rows-[0fr] opacity-0"}`}
            id="huggingface-mcp-tools"
            inert={!open}
          >
            <div className="min-h-0 overflow-hidden">
              <div className="space-y-3 pt-3">
                <ul className="max-h-36 space-y-2 overflow-y-auto">
                  {connection.tools.map((tool) => (
                    <li className="flex items-center justify-between gap-2" key={tool.name}>
                      <span className="min-w-0 truncate text-xs text-foreground">{tool.name}</span>
                      <Switch
                        aria-label={`${tool.name} tool`}
                        checked={tool.enabled}
                        disabled={setEnabled.isPending || !connection.enabled}
                        onCheckedChange={(enabled) =>
                          setEnabled.mutate({ enabled, tool: tool.name })
                        }
                        size="sm"
                      />
                    </li>
                  ))}
                </ul>
                <ConfirmDialog
                  confirmLabel="Disconnect"
                  description="Removes the connection. The agent loses these tools on its next turn."
                  destructive
                  isPending={disconnect.isPending}
                  onConfirm={async () => {
                    await disconnect.mutateAsync();
                  }}
                  title="Disconnect Hugging Face?"
                  trigger={
                    <Button size="sm" variant="secondary">
                      Disconnect
                    </Button>
                  }
                />
              </div>
            </div>
          </div>
        )}
      </Card>
      {!compact && (
        <Dialog onOpenChange={setOpen} open={open}>
          <DialogContent size="sm">
            <DialogHeader>
              <DialogTitle>{connected ? "Hugging Face" : "Connect Hugging Face"}</DialogTitle>
            </DialogHeader>
            <DialogBody className="space-y-4">
              {status.isError ? (
                <Alert variant="destructive">
                  Could not load the Hugging Face connection.{" "}
                  <Button onClick={() => void status.refetch()} size="xs" variant="secondary">
                    Retry
                  </Button>
                </Alert>
              ) : connected && connection ? (
                <>
                  <p className="text-sm text-foreground">
                    {connection.toolCount.toLocaleString()} tools
                  </p>
                  {connection.tools.length > 0 && (
                    <ul className="max-h-40 space-y-1 overflow-y-auto text-xs text-muted-foreground">
                      {connection.tools.map((tool) => (
                        <li key={tool.name}>{tool.name}</li>
                      ))}
                    </ul>
                  )}
                  <div className="border-t border-border/70 pt-3">
                    <ConfirmDialog
                      confirmLabel="Disconnect"
                      description="Removes the connection. The agent loses these tools on its next turn."
                      destructive
                      isPending={disconnect.isPending}
                      onConfirm={async () => {
                        await disconnect.mutateAsync();
                      }}
                      title="Disconnect Hugging Face?"
                      trigger={
                        <Button size="sm" variant="secondary">
                          Disconnect
                        </Button>
                      }
                    />
                  </div>
                </>
              ) : null}
            </DialogBody>
          </DialogContent>
        </Dialog>
      )}
    </>
  );
}
