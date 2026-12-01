import {
  type QueryClient,
  useInfiniteQuery,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";

import apiClient from "@/client";
import type { Experiment, ExperimentDetail, ExperimentRun } from "@/openapi";

const PAGE = 50;

export const experimentsKey = (projectId: string | undefined) => ["experiments", projectId];
export const experimentKey = (id: string, revision?: number) => [
  "experiment",
  id,
  revision ?? null,
];
const runKey = (id: string | undefined) => ["experiment-run", id];

export function invalidateExperiment(qc: QueryClient, id: string) {
  void qc.invalidateQueries({ queryKey: ["experiment", id] });
  void qc.invalidateQueries({ queryKey: ["experiment-run"] });
  void qc.invalidateQueries({ queryKey: ["experiments"] });
}

/** The project's experiments, newest change first, a page at a time. */
export function useExperimentsQuery(projectId: string | undefined, search = "") {
  return useInfiniteQuery({
    enabled: !!projectId,
    // A full page means more may follow.
    getNextPageParam: (page: Experiment[], pages) =>
      page.length === PAGE ? pages.length * PAGE : undefined,
    initialPageParam: 0,
    queryFn: ({ pageParam }) =>
      apiClient.experiments.experimentsList({ offset: pageParam, project: projectId!, search }),
    queryKey: [...experimentsKey(projectId), search],
    refetchInterval: 30_000,
  });
}

export const experimentDetail = (id: string, revision?: number) => ({
  queryFn: () => apiClient.experiments.experimentsRetrieve({ id, revision }),
  queryKey: experimentKey(id, revision),
});

export function useExperimentQuery(id: string, revision?: number) {
  return useQuery(experimentDetail(id, revision));
}

export function useExperimentRunQuery(id: string | undefined, active: boolean) {
  return useQuery({
    enabled: !!id,
    queryFn: () => apiClient.experimentRuns.experimentRunsRetrieve({ id: id! }),
    queryKey: runKey(id),
    // The stream announces changes; this covers a dropped connection while it runs.
    refetchInterval: active ? 15_000 : false,
  });
}

export function useStageCatalogQuery() {
  return useQuery({
    queryFn: () => apiClient.experiments.experimentsCatalogList(),
    queryKey: ["experiment-catalog"],
    staleTime: Number.POSITIVE_INFINITY,
  });
}

export function useRenameExperimentMutation() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ id, name }: { id: string; name: string }) =>
      apiClient.experiments.experimentsPartialUpdate({
        id,
        patchedExperimentRenameRequest: { name },
      }),
    onSuccess: (saved) => invalidateExperiment(qc, saved.id),
  });
}

export function useDeleteExperimentMutation() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => apiClient.experiments.experimentsDestroy({ id }),
    onSuccess: (_, id) => invalidateExperiment(qc, id),
  });
}

export function useRunActionMutation(experimentId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({
      run,
      action,
    }: {
      run: string;
      action: "stop" | "retry";
    }): Promise<ExperimentRun> =>
      action === "stop"
        ? apiClient.experimentRuns.experimentRunsStopCreate({ id: run })
        : apiClient.experimentRuns.experimentRunsRetryCreate({ id: run }),
    onSuccess: (run) => {
      qc.setQueryData(runKey(run.id), run);
      invalidateExperiment(qc, experimentId);
    },
  });
}

export function setExperiment(qc: QueryClient, saved: ExperimentDetail) {
  qc.setQueryData(experimentKey(saved.id), saved);
  void qc.invalidateQueries({ queryKey: experimentsKey(saved.project) });
}
