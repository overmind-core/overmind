import { useEffect, useMemo, useRef } from "react";

import { useQueries } from "@tanstack/react-query";
import { useNavigate } from "@tanstack/react-router";

import apiClient from "@/client";
import { showJobCompletionToast } from "@/components/job-completion-toast";
import { useAuthContext } from "@/contexts/auth-context";
import { useAllEvalRunsQuery } from "@/hooks/use-evaluations";
import { useFinetuningJobsQuery } from "@/hooks/use-finetuning";
import { launchJobTab, launchRecordedTab } from "@/lib/launched-tabs";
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
  void navigate({
    params: { runId: job.id },
    search: (prev) => ({ ...prev, projectId }),
    to: "/evaluations/runs/$runId",
  });
}

const NATIVE_RUNNING = ["running", "predicting", "scoring"];

export function useRunningJobs(projectId: string | undefined) {
  const { user } = useAuthContext();
  const navigate = useNavigate();
  const ftQuery = useFinetuningJobsQuery(projectId, 15_000);
  const evalQuery = useAllEvalRunsQuery(projectId, 15_000);
  const nativeRunning = useQueries({
    combine: (results) => results.flatMap((result) => result.data?.results ?? []),
    queries: NATIVE_RUNNING.map((state) => ({
      enabled: !!projectId,
      queryFn: () =>
        apiClient.nativeEvaluations.nativeEvaluationsList({ project: projectId, state }),
      queryKey: ["native-evaluations-running", projectId, state],
      refetchInterval: 5000,
    })),
  });
  const ftResults = ftQuery.data?.results;
  const evalResults = evalQuery.data?.results;
  const running = useMemo(
    () => buildRunningJobs({ evalRuns: evalResults, finetuning: ftResults }),
    [evalResults, ftResults]
  );

  // Each running job opens its own workspace tab once per session.
  useEffect(() => {
    if (!projectId || !user?.id) return;
    for (const job of running) launchJobTab(job, projectId, user.id);
    for (const plan of nativeRunning)
      launchRecordedTab({
        jobKey: `native:${plan.id}`,
        path: `/evaluations/runs/${plan.id}`,
        search: { format: "decision", projectId },
        section: "/evaluations",
        title: plan.name,
        userId: user.id,
      });
  }, [projectId, user?.id, running, nativeRunning]);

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
    if (!ftQuery.isFetched || !evalQuery.isFetched) return;

    const latest = { evalRuns: evalResults, finetuning: ftResults };
    const current = buildRunningJobs(latest);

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
  }, [projectId, ftResults, evalResults, ftQuery.isFetched, evalQuery.isFetched, navigate]);

  return {
    clearUnseenCompletions,
    isLoading: !!projectId && (ftQuery.isLoading || evalQuery.isLoading) && running.length === 0,
    running,
    unseenCompletions,
  };
}
