import { useEffect, useState } from "react";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useSearch } from "@tanstack/react-router";
import { toast } from "sonner";

import api from "@/client";
import { Alert } from "@/components/ui/alert";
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
import { notify } from "@/lib/notify";
import { type McpConnection, ProviderEa6Enum } from "@/openapi";

const SEARCH = "hugging face huggingface hub mcp models datasets papers";

export function HuggingFaceCard({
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
  const search = useSearch({ from: "/_auth/integrations" });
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
  if (!SEARCH.includes(query.trim().toLowerCase()) || (connectedOnly && !connection?.connected))
    return null;
  const connected = connection?.connected;
  return (
    <>
      <Card className="flex min-w-0 flex-col gap-2 bg-wash-subtle p-3 transition-colors duration-200 motion-safe:animate-in motion-safe:fade-in-0 motion-safe:slide-in-from-bottom-2">
        <div className="flex min-w-0 items-center gap-2">
          <img
            alt=""
            className="size-8 shrink-0 object-contain"
            src="https://huggingface.co/front/assets/huggingface_logo-noborder.svg"
          />
          <span className="min-w-0 flex-1 truncate text-sm font-medium">Hugging Face</span>
          <Button
            aria-label={connected ? "Manage Hugging Face" : "Connect Hugging Face"}
            className={connected ? "text-success" : ""}
            disabled={!!projectId && (status.isPending || connect.isPending)}
            onClick={() => {
              if (!projectId) {
                onRequireProject();
                return;
              }
              if (connected) {
                setOpen(true);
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
            {connected ? "Connected" : "Connect"}
          </Button>
        </div>
        <p className="line-clamp-2 text-xs leading-5 text-muted-foreground">
          Hub models, datasets and papers for the agent.
        </p>
      </Card>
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
    </>
  );
}
