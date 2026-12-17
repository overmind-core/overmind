import { useEffect, useState } from "react";

import { useQueries, useQuery } from "@tanstack/react-query";

import api from "@/client";
import { CONNECTORS } from "@/components/connectors";
import { datasetDisplayName } from "@/hooks/use-datasets";
import { type MentionEntity, type SourceGroup, sourceGroups } from "@/lib/entity-mentions";

async function sources(group: SourceGroup, project: string, search: string, signal: AbortSignal) {
  const args = { page: 1, pageSize: 20, project, search: search || undefined };
  const entity = (
    id: string,
    label: string,
    path: string,
    extra: Record<string, string> = {}
  ): MentionEntity => ({
    group,
    href: `${path}?${new URLSearchParams({ projectId: project, ...extra })}`,
    id,
    label: label.replace(/\s+/g, " ").trim() || id,
  });
  switch (group) {
    case "Agents": {
      // The cards endpoint only filters by project.
      const items: MentionEntity[] = [];
      for (let page = 1; ; page++) {
        const response = await api.managedAgents.managedAgentsCardsList(
          { page, pageSize: 100, project },
          { signal }
        );
        for (const agent of response.results) {
          items.push({
            ...entity(agent.id, agent.name, "/bots", { bot: agent.id }),
            description: agent.goal,
            enabled: agent.enabled,
            icon: agent.icon,
            status: agent.activityState ?? (agent.enabled ? "ready" : "paused"),
          });
        }
        if (!response.next) return items;
      }
    }
    case "Integrations": {
      const items: MentionEntity[] = [];
      for (let page = 1; ; page++) {
        const response = await api.connectorCredentials.connectorCredentialsList(
          { page, pageSize: 100, project },
          { signal }
        );
        for (const connection of response.results) {
          if (!connection.isActive || connection.project !== project) continue;
          const source = connection.connectorType;
          const provider = CONNECTORS.find((item) => item.type === source)?.label ?? source;
          const label =
            connection.name && connection.name !== provider
              ? `${provider} · ${connection.name}`
              : provider;
          items.push({
            ...entity(connection.id, label, "/integrations", {
              connector: connection.id,
              provider: source,
            }),
            source,
          });
        }
        if (!response.next) return items;
      }
    }
    case "Datasets":
      return (await api.datasets.datasetsList(args, { signal })).results.map((d) =>
        entity(d.id, datasetDisplayName(d), `/datasets/${d.id}`)
      );
    case "Capabilities":
      return (await api.capabilities.capabilitiesList(args, { signal })).results.map((d) => ({
        ...entity(d.id, d.name, `/capabilities/${d.id}`),
        description: [
          d.activeModel || d.model,
          d.traceCount != null ? `${d.traceCount.toLocaleString()} traces` : null,
          d.description,
        ]
          .filter(Boolean)
          .join(" · "),
      }));
    case "Benchmarks":
      return (await api.evalSets.evalSetsList(args, { signal })).results
        .filter((d) => d.project === project)
        .map((d) => ({
          ...entity(d.id, d.name, "/evaluations", { evalSet: d.id, view: "sets" }),
          description: [d.criteria?.length ? `${d.criteria.length} criteria` : null, d.description]
            .filter(Boolean)
            .join(" · "),
        }));
    case "Evaluations":
      return (await api.evalRuns.evalRunsList(args, { signal })).results.map((d) => ({
        ...entity(d.id, d.name || d.id, `/evaluations/runs/${d.id}`),
        description: [d.status, d.datasetName, d.resolvedModel || d.modelName]
          .filter(Boolean)
          .join(" · "),
      }));
    case "Training runs":
      return (await api.finetuningJobs.finetuningJobsRunsList(args, { signal })).results.map(
        (d) => ({
          ...entity(d.runId, d.jobs[0]?.name || d.runId, "/training", { groupId: d.runId }),
          description: [...new Set(d.jobs.flatMap((job) => [job.status, job.baseModel]))].join(
            " · "
          ),
          model: d.jobs[0]?.baseModel,
        })
      );
    case "Deployed models":
      return (await api.deployedModels.deployedModelsList(args, { signal })).results.map((d) => ({
        ...entity(d.id, d.modelId, `/inference/${d.id}`),
        description: [d.status, d.baseModelId, d.gpuType].filter(Boolean).join(" · "),
        model: d.baseModelId || d.modelId,
      }));
  }
}

// The composer supplies datasets from its existing inventory.
const automaticJobGroups: SourceGroup[] = ["Benchmarks", "Evaluations", "Training runs"];

export function useMentionEntities(
  project: string,
  query: string | null,
  group: SourceGroup | null,
  inventory = false
) {
  const [term, setTerm] = useState("");
  useEffect(() => {
    const timer = setTimeout(() => setTerm(query ?? ""), 150);
    return () => clearTimeout(timer);
  }, [query]);
  const search = query ? term : "";
  const groups = group ? [group] : inventory ? automaticJobGroups : sourceGroups;
  const enabled =
    !!project && query !== null && query === search && (inventory || !!group || !!search);
  const integrations = enabled && groups.includes("Integrations");
  const slack = useQuery({
    enabled: integrations,
    queryFn: ({ signal }) =>
      api.slackIntegrations.slackIntegrationsRetrieve({ id: project }, { signal }),
    queryKey: ["slack-integration", project],
    staleTime: 30000,
  });
  const mcp = useQuery({
    enabled: integrations,
    queryFn: ({ signal }) => api.mcpConnections.mcpConnectionsRetrieve({ id: project }, { signal }),
    queryKey: ["mcp-connections", project],
    staleTime: 30000,
  });
  const results = useQueries({
    queries: groups.map((name) => ({
      enabled,
      queryFn: ({ signal }: { signal: AbortSignal }) => sources(name, project, search, signal),
      queryKey: [
        "mention-entities",
        project,
        name,
        name === "Agents" || name === "Integrations" ? "" : search,
      ],
      staleTime: name === "Agents" ? 5000 : 30000,
    })),
  });
  return {
    loading:
      results.some((r) => r.isFetching) ||
      search !== (query ?? "") ||
      (integrations && (slack.isFetching || mcp.isFetching)),
    sections: results.map((result, index) => {
      const group = groups[index];
      const items: MentionEntity[] = [...(result.data ?? [])];
      if (group === "Integrations") {
        const add = (source: string, label: string) =>
          items.push({
            group,
            href: `/integrations?${new URLSearchParams({ projectId: project, provider: source })}`,
            id: source,
            label,
            source,
          });
        if (slack.data?.connected) add("slack", "Slack");
        if (
          mcp.data?.connections.some(
            (c) => c.provider === "huggingface" && c.connected && c.enabled
          )
        )
          add("huggingface", "Hugging Face");
      }
      return {
        error: result.isError || (group === "Integrations" && (slack.isError || mcp.isError)),
        group,
        items:
          search !== query
            ? []
            : search && (group === "Agents" || group === "Integrations")
              ? items.filter(
                  (item) =>
                    item.label.toLowerCase().includes(search.toLowerCase()) ||
                    item.source?.toLowerCase().includes(search.toLowerCase())
                )
              : items,
      };
    }),
  };
}
