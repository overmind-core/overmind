// Adapted from https://www.aisdkagents.com/ai-components/run-finished-toast
import { motion, useReducedMotion } from "motion/react";
import { toast } from "sonner";

import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import { completionToastCopy, type RunningJobItem } from "@/lib/running-jobs";

export function JobCompletionToast({
  jobs,
  onView,
  onDismiss,
}: {
  jobs: RunningJobItem[];
  onView: (job: RunningJobItem) => void;
  onDismiss: () => void;
}) {
  const reduce = useReducedMotion();
  const failed = jobs.filter((job) => job.status === "failed").length;
  const cancelled = jobs.filter((job) => job.status === "cancelled").length;
  const copy = completionToastCopy(jobs[0]);
  return (
    <motion.div className="flex w-full items-center gap-2" layout={!reduce} role="status">
      <span
        className={`grid size-7 shrink-0 place-items-center rounded-md ${failed ? "bg-destructive/10 text-destructive" : cancelled ? "bg-warning/10 text-warning" : "bg-success/10 text-success"}`}
      >
        {failed ? (
          <Icon.warning className="size-4" />
        ) : cancelled ? (
          <Icon.close className="size-4" />
        ) : (
          <Icon.success className="size-4" />
        )}
      </span>
      <div className="min-w-0 flex-1">
        <p className="text-xs font-medium leading-4">
          {jobs.length === 1 ? copy.message : `${jobs.length} runs finished`}
        </p>
        <p className="mt-0.5 text-xs font-normal text-muted-foreground">
          {jobs.length === 1
            ? copy.description
            : `${jobs.length - failed - cancelled} completed · ${failed} failed · ${cancelled} cancelled`}
        </p>
        {jobs.length > 1 && (
          <div className="mt-2 flex flex-col gap-1">
            {jobs.map((job) => (
              <button
                className="truncate text-left text-xs text-muted-foreground hover:text-foreground"
                key={job.key}
                onClick={() => {
                  onView(job);
                  onDismiss();
                }}
                type="button"
              >
                {job.title} · {job.status}
              </button>
            ))}
          </div>
        )}
      </div>
      {jobs.length === 1 && (
        <Button
          onClick={() => {
            onView(jobs[0]);
            onDismiss();
          }}
          size="xs"
          variant="secondary"
        >
          Open
        </Button>
      )}
      <Button aria-label="Dismiss notification" onClick={onDismiss} size="icon-xs" variant="ghost">
        <Icon.close />
      </Button>
    </motion.div>
  );
}

// A single poll can finish several runs. Group those without losing each destination.
export function showJobCompletionToast(
  jobs: RunningJobItem[],
  onView: (job: RunningJobItem) => void
) {
  if (!jobs.length) return;
  toast.custom(
    (id) => <JobCompletionToast jobs={jobs} onDismiss={() => toast.dismiss(id)} onView={onView} />,
    {
      duration: jobs.some((job) => job.status === "failed") ? Infinity : 10000,
      id: `finished:${jobs
        .map((job) => job.key)
        .sort()
        .join(":")}`,
    }
  );
}
