import { useEffect, useRef } from "react";

import { useQuery } from "@tanstack/react-query";
import { useNavigate } from "@tanstack/react-router";

import apiClient from "@/client";
import { showJobCompletionToast } from "@/components/job-completion-toast";
import { useAuthContext } from "@/contexts/auth-context";
import { useAllEvalRunsQuery } from "@/hooks/use-evaluations";
import { useFinetuningJobsQuery } from "@/hooks/use-finetuning";
import { useOptimizerExperimentsQuery } from "@/hooks/use-optimizer";
import { launchJobTab, launchRecordedTab, runningNativeEvaluations } from "@/lib/launched-tabs";
import {
  buildRunningJobs,
  detectCompletedJobs,
  type RunningJobItem,
  rememberActive,
} from "@/lib/running-jobs";
import {
  clearUnseenCompletions,
  pushUnseenCompletions,
  useUnseenCompletions,
} from "@/lib/unseen-job-completions";

export function navigateToJob(
  navigate: ReturnType<typeof useNavigate>,
  job: RunningJobItem,
  projectId: string
) {
  if (job.kind === "finetuning") {
    void navigate({
      search: (prev) => ({
        ...prev,
        groupId: job.groupId ?? job.id,
        jobId: job.id,
        projectId,
        view: "jobs",
      }),
      to: "/training",
    });
    return;
  }
  if (job.kind === "optimizer") {
    void navigate({
      params: { experimentId: job.id },
      search: (prev) => ({ ...prev, projectId }),
      to: "/optimiser/$experimentId",
    });
    return;
  }
  void navigate({
    params: { runId: job.id },
    search: (prev) => ({ ...prev, projectId }),
    to: "/evaluations/runs/$runId",
  });
}

export function useRunningJobs(projectId: string | undefined) {
  const { user } = useAuthContext();
  const navigate = useNavigate();
  const ftQuery = useFinetuningJobsQuery(projectId, 15_000);
  const evalQuery = useAllEvalRunsQuery(projectId, 15_000);
  const optimizerQuery = useOptimizerExperimentsQuery(projectId, 15_000);

  const nativeQuery = useQuery({
    enabled: !!projectId,
    queryFn: () =>
      apiClient.nativeEvaluations.nativeEvaluationsList({
        ordering: "-created_at",
        pageSize: 100,
        project: projectId,
      }),
    queryKey: ["native-evaluation-launches", projectId],
    refetchInterval: 5000,
  });
  useEffect(() => {
    if (!projectId || !user?.id || !nativeQuery.data) return;
    for (const plan of runningNativeEvaluations(nativeQuery.data.results)) {
      launchRecordedTab({
        jobKey: `native:${plan.id}`,
        path: `/evaluations/runs/${plan.id}`,
        search: { format: "decision", projectId },
        section: "/evaluations",
        title: plan.name,
        userId: user.id,
      });
    }
  }, [nativeQuery.data, projectId, user?.id]);

  const ftResults = ftQuery.data?.results;
  const evalResults = evalQuery.data?.results;
  const optimizerResults = optimizerQuery.data?.results;

  useEffect(() => {
    if (!projectId || !user?.id) return;
    for (const job of buildRunningJobs({
      evalRuns: evalResults,
      finetuning: ftResults,
      optimizerExperiments: optimizerResults,
    }))
      launchJobTab(job, projectId, user.id);
  }, [projectId, user?.id, ftResults, evalResults, optimizerResults]);

  const running = buildRunningJobs({
    evalRuns: evalResults,
    finetuning: ftResults,
    optimizerExperiments: optimizerResults,
  });

  const unseenCompletions = useUnseenCompletions();
  const previouslyActive = useRef(new Map<string, RunningJobItem>());
  const hydratedForProject = useRef<string | undefined>(undefined);

  useEffect(() => {
    if (hydratedForProject.current !== projectId) {
      hydratedForProject.current = undefined;
      previouslyActive.current = new Map();
      clearUnseenCompletions();
    }

    if (!projectId) return;
    if (!ftQuery.isFetched || !evalQuery.isFetched || !optimizerQuery.isFetched) {
      return;
    }

    const current = buildRunningJobs({
      evalRuns: evalResults,
      finetuning: ftResults,
      optimizerExperiments: optimizerResults,
    });
    const latest = {
      evalRuns: evalResults,
      finetuning: ftResults,
      optimizerExperiments: optimizerResults,
    };

    if (hydratedForProject.current !== projectId) {
      previouslyActive.current = new Map(current.map((j) => [j.key, j]));
      hydratedForProject.current = projectId;
      return;
    }

    const completed = detectCompletedJobs(previouslyActive.current, current, latest);
    rememberActive(previouslyActive.current, current, completed);

    if (completed.length === 0) return;

    pushUnseenCompletions(completed);

    showJobCompletionToast(completed, (job) => navigateToJob(navigate, job, projectId));
  }, [
    projectId,
    ftResults,
    evalResults,
    optimizerResults,
    ftQuery.isFetched,
    evalQuery.isFetched,
    optimizerQuery.isFetched,
    navigate,
  ]);

  return {
    clearUnseenCompletions,
    isLoading: !!projectId && (ftQuery.isLoading || evalQuery.isLoading) && running.length === 0,
    running,
    unseenCompletions,
  };
}
