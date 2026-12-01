import { useEffect, useState } from "react";

import { useQueries } from "@tanstack/react-query";

import apiClient from "@/client";
import type { MentionEntity } from "@/lib/entity-mentions";

const GROUPS = ["Evaluations", "Benchmarks", "Datasets", "Capabilities"] as const;
export const MENTION_PAGE = 20;

/** Project records the composer may mention, searched by name: 20 per group. */
export function useMentionEntities(project: string, query: string | null) {
  const [search, setSearch] = useState(query ?? "");
  useEffect(() => {
    const timer = setTimeout(() => setSearch(query ?? ""), 150);
    return () => clearTimeout(timer);
  }, [query]);
  const args = { pageSize: MENTION_PAGE, project, search };
  const entity = (
    group: string,
    id: string,
    label: string,
    path: string,
    extra = {}
  ): MentionEntity => ({
    group,
    href: `${path}?${new URLSearchParams({ projectId: project, ...extra })}`,
    id,
    label,
  });
  const fetchers = [
    async () =>
      (await apiClient.evalRuns.evalRunsList(args)).results.map((run) =>
        entity("Evaluations", run.id, run.name || run.id, `/evaluations/runs/${run.id}`)
      ),
    async () =>
      (await apiClient.evalSets.evalSetsList({ ...args, ordering: "name" })).results.map((set) =>
        entity("Benchmarks", set.id, set.name, "/evaluations", { evalSet: set.id, view: "sets" })
      ),
    async () =>
      (await apiClient.datasets.datasetsList(args)).results.map((dataset) =>
        entity("Datasets", dataset.id, dataset.name, `/datasets/${dataset.id}`)
      ),
    async () =>
      (await apiClient.capabilities.capabilitiesList(args)).results.map((capability) =>
        entity("Capabilities", capability.id, capability.name, `/capabilities/${capability.id}`)
      ),
  ];
  const results = useQueries({
    queries: fetchers.map((queryFn, index) => ({
      enabled: !!project && query !== null,
      queryFn,
      queryKey: ["mention-entities", project, GROUPS[index], search],
      staleTime: 30_000,
    })),
  });
  return {
    loading: results.some((result) => result.isFetching) || search !== (query ?? ""),
    sections: results.map((result, index) => ({
      error: result.isError,
      group: GROUPS[index],
      items: search === (query ?? "") ? (result.data ?? []) : [],
    })),
  };
}
