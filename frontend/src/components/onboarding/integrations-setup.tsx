import { useEffect, useRef, useState } from "react";

import { useQuery } from "@tanstack/react-query";

import api from "@/client";
import { CONNECTORS, ConnectorDialog, type ConnectorMeta } from "@/components/connectors";
import { HuggingFaceCard } from "@/components/connectors/huggingface-card";
import { SlackCard } from "@/components/connectors/slack-card";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Icon } from "@/components/ui/icons";
import { LoadingState } from "@/components/ui/spinner";

export function IntegrationsSetup({
  projectId,
  onRequireProject,
  onPreview,
}: {
  projectId: string;
  onPreview: (integration: string) => void;
  onRequireProject: () => void;
}) {
  const [selected, setSelected] = useState<ConnectorMeta | null>(null);
  const [expanded, setExpanded] = useState<string | null>(null);
  const credentials = useQuery({
    enabled: !!projectId,
    queryFn: () => api.connectorCredentials.connectorCredentialsList({ project: projectId }),
    queryKey: ["connector-credentials", projectId],
  });
  const previous = useRef<typeof credentials.data>(undefined);
  useEffect(() => {
    if (previous.current && credentials.data) {
      const added = credentials.data.results?.find(
        (item) => !previous.current?.results?.some((old) => old.id === item.id)
      );
      if (added) onPreview(added.connectorType);
    }
    previous.current = credentials.data;
  }, [credentials.data, onPreview]);
  return (
    <div className="min-h-0 flex-1 space-y-2 overflow-y-auto pr-1">
      <SlackCard
        compact
        connectedOnly={false}
        onRequireProject={onRequireProject}
        projectId={projectId}
        query=""
      />
      <HuggingFaceCard
        compact
        connectedOnly={false}
        onRequireProject={onRequireProject}
        projectId={projectId}
        query=""
      />
      {projectId && credentials.isPending ? (
        <LoadingState label="Loading connections" />
      ) : credentials.isError ? (
        <div
          className="flex items-center justify-between gap-2 text-sm text-destructive"
          role="alert"
        >
          Could not load connections.
          <Button onClick={() => void credentials.refetch()} size="sm" variant="secondary">
            Retry
          </Button>
        </div>
      ) : (
        CONNECTORS.map((meta) => {
          const existing = credentials.data?.results?.find(
            (item) => item.connectorType === meta.type
          );
          const connected = !!existing;
          return (
            <Card className="border-auth-border bg-auth-panel px-4 py-3" key={meta.type}>
              <div className="flex items-center gap-3">
                <img alt="" className="size-6 shrink-0 object-contain" src={meta.logoUrl} />
                <Badge size="chip" variant="secondary">
                  {meta.label}
                </Badge>
                <Button
                  aria-controls={connected ? `onboarding-${meta.type}-details` : undefined}
                  aria-expanded={connected ? expanded === meta.type : undefined}
                  aria-label={`${connected ? "Manage" : "Connect"} ${meta.label}`}
                  className="ml-auto"
                  data-connected={connected ? "true" : undefined}
                  onClick={() => {
                    onPreview(meta.type);
                    if (connected) setExpanded(expanded === meta.type ? null : meta.type);
                    else if (projectId) setSelected(meta);
                    else onRequireProject();
                  }}
                  size="xs"
                  variant="secondary"
                >
                  {connected ? <Icon.success /> : <Icon.add />}
                  {connected ? "Connected" : "Connect"}
                  {connected && <Icon.chevronDown className="size-3" />}
                </Button>
              </div>
              {connected && (
                <div
                  aria-hidden={expanded !== meta.type}
                  className={`grid transition-[grid-template-rows,opacity] duration-200 motion-reduce:transition-none ${expanded === meta.type ? "grid-rows-[1fr] opacity-100" : "grid-rows-[0fr] opacity-0"}`}
                  id={`onboarding-${meta.type}-details`}
                  inert={expanded !== meta.type}
                >
                  <div className="min-h-0 overflow-hidden">
                    <div className="space-y-3 pt-3">
                      <p className="text-xs text-muted-foreground">{meta.description}</p>
                      {existing.baseUrl && (
                        <p className="truncate text-xs text-muted-foreground">{existing.baseUrl}</p>
                      )}
                      <Button onClick={() => setSelected(meta)} size="xs" variant="secondary">
                        Manage connection
                      </Button>
                    </div>
                  </div>
                </div>
              )}
            </Card>
          );
        })
      )}
      {selected && projectId && (
        <ConnectorDialog
          existing={credentials.data?.results?.find((item) => item.connectorType === selected.type)}
          meta={selected}
          onClose={() => setSelected(null)}
          open
          projectId={projectId}
        />
      )}
    </div>
  );
}
