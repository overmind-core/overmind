import { useEffect, useState } from "react";

import { useQueries } from "@tanstack/react-query";

import apiClient from "@/client";
import type { MentionEntity } from "@/lib/entity-mentions";

const groups = ["Agents", "Evaluations", "Benchmarks", "Datasets", "Capabilities"];

export function useMentionEntities(project: string, query: string | null) {
  const [search, setSearch] = useState(query ?? "");
  useEffect(() => {
    const timer = setTimeout(() => setSearch(query ?? ""), 150);
    return () => clearTimeout(timer);
  }, [query]);
  const args = { pageSize: 20, project, search };
  const entity = (
    group: string,
    id: string,
    label: string,
    path: string,
    extra: Record<string, string> = {},
    meta: Pick<MentionEntity, "icon" | "status" | "enabled"> = {}
  ): MentionEntity => ({
    group,
    href: `${path}?${new URLSearchParams({ projectId: project, ...extra })}`,
    id,
    label,
    ...meta,
  });
  const queries: (() => Promise<MentionEntity[]>)[] = [
    async () => {
      const needle = search.trim().toLowerCase();
      const response = await apiClient.managedAgents.managedAgentsCardsList({ page: 1, project });
      return response.results
        .filter((agent) => !needle || agent.name.toLowerCase().includes(needle))
        .slice(0, 12)
        .map((agent) =>
          entity(
            "Agents",
            agent.id,
            agent.name,
            "/bots",
            { bot: agent.id },
            {
              enabled: agent.enabled,
              icon: agent.icon,
              status: agent.activityState ?? (agent.enabled ? "ready" : "paused"),
            }
          )
        );
    },
    async () =>
      (await apiClient.evalRuns.evalRunsList(args)).results.map((d) =>
        entity("Evaluations", d.id, d.name || d.id, `/evaluations/runs/${d.id}`)
      ),
    async () => {
      const items: MentionEntity[] = [];
      for (let page = 1; ; page++) {
        const response = await apiClient.evalSets.evalSetsList({
          ordering: "name",
          page,
          pageSize: 100,
          search,
        });
        items.push(
          ...response.results
            .filter((set) => set.project === project)
            .map((set) =>
              entity("Benchmarks", set.id, set.name, "/evaluations", {
                evalSet: set.id,
                view: "sets",
              })
            )
        );
        if (!response.next || items.length >= 20) return items.slice(0, 20);
      }
    },
    async () =>
      (await apiClient.datasets.datasetsList(args)).results.map((d) =>
        entity("Datasets", d.id, d.name, `/datasets/${d.id}`)
      ),
    async () =>
      (await apiClient.capabilities.capabilitiesList(args)).results.map((d) =>
        entity("Capabilities", d.id, d.name, `/capabilities/${d.id}`)
      ),
  ];
  const results = useQueries({
    queries: queries.map((queryFn, index) => ({
      enabled: !!project && query !== null,
      queryFn,
      queryKey: ["mention-entities", project, groups[index], search],
      staleTime: index === 0 ? 5000 : 30000,
    })),
  });
  return {
    loading: results.some((result) => result.isFetching) || search !== (query ?? ""),
    sections: results.map((result, index) => ({
      error: result.isError,
      group: groups[index],
      items: search === (query ?? "") ? (result.data ?? []) : [],
    })),
  };
}
