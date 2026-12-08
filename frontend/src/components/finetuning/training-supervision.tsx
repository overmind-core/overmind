import { useId, useState } from "react";

import { useQuery } from "@tanstack/react-query";
import { AnimatePresence, motion, useReducedMotion } from "motion/react";

import api from "@/client";
import { ThinkingEye } from "@/components/ai-components/thinking-state";
import { ActivityHistory } from "@/components/research/activity-history";
import { trainingHistory } from "@/components/research/training-history-data";
import { Alert } from "@/components/ui/alert";
import { Card } from "@/components/ui/card";
import { Icon } from "@/components/ui/icons";
import { LoadingState } from "@/components/ui/spinner";
import { errorMessage } from "@/lib/notify";
import { trainingCheckHistory } from "./training-check-history";
import { fetchTrainingMonitoring } from "./training-checks";

export function TrainingSupervision({
  jobId,
  status,
  terminal,
  objective,
}: {
  jobId: string;
  status: string;
  terminal: boolean;
  objective?: string;
}) {
  const reduceMotion = useReducedMotion();
  const [expanded, setExpanded] = useState(false);
  const contentId = useId();
  const history = useQuery({
    queryFn: ({ signal }) => fetchTrainingMonitoring(jobId, signal),
    queryKey: ["training-validation-loss", jobId],
    refetchInterval: terminal ? false : 5000,
  });
  const agent = useQuery({
    queryFn: ({ signal }) =>
      api.finetuningJobs.finetuningJobsTrainingAgentRetrieve({ id: jobId }, { signal }),
    queryKey: ["training-agent", jobId],
    refetchInterval: terminal ? false : 5000,
  });
  const reviews = trainingHistory(agent.data)
    .reverse()
    .map((entry) => ({
      actor: entry.author,
      at: entry.createdAt,
      details: entry.details,
      id: entry.id,
      reason: entry.reason,
      state: entry.state,
      title: entry.title,
    }));
  const entries = [...reviews, ...trainingCheckHistory(history.data?.checks ?? [], objective)].sort(
    (a, b) => new Date(b.at).getTime() - new Date(a.at).getTime()
  );
  const runActive = [
    "preprocessing",
    "queued",
    "preparing",
    "submission_unknown",
    "running",
  ].includes(status);
  return (
    <Card aria-label="Training supervision" className="min-w-0 overflow-hidden">
      <button
        aria-controls={contentId}
        aria-expanded={expanded}
        className="flex w-full items-center gap-3 p-4 text-left hover:bg-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        onClick={() => setExpanded((value) => !value)}
        type="button"
      >
        <div className="flex min-w-0 flex-1 items-center gap-3">
          <span className="flex size-6 shrink-0 items-center justify-center">
            <ThinkingEye blinking={runActive && !reduceMotion} />
          </span>
          <span className="min-w-0 flex-1 text-sm">Training agent</span>
        </div>
        <Icon.chevronDown
          className={`size-4 text-muted-foreground transition-transform ${expanded ? "rotate-180" : ""}`}
        />
      </button>
      <AnimatePresence initial={false}>
        {expanded && (
          <motion.div
            animate={{ height: "auto", opacity: 1 }}
            className="overflow-hidden"
            exit={{ height: 0, opacity: 0 }}
            id={contentId}
            initial={{ height: 0, opacity: 0 }}
            key="activity"
            transition={{ duration: reduceMotion ? 0 : 0.2 }}
          >
            <div className="max-h-[32rem] min-h-0 overflow-y-auto px-4 pb-4">
              {agent.isPending && history.isPending ? (
                <LoadingState label="Loading training supervision" />
              ) : (
                <>
                  {(agent.error || history.error) && (
                    <Alert variant="destructive">
                      {errorMessage(
                        agent.error || history.error,
                        "Couldn't load all training activity"
                      )}
                    </Alert>
                  )}
                  <ActivityHistory
                    animateEntries
                    entries={entries}
                    key={entries[0]?.id ?? "empty"}
                    plainDetails
                  />
                </>
              )}
            </div>
          </motion.div>
        )}
      </AnimatePresence>
    </Card>
  );
}
