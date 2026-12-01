import { toast } from "sonner";

import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import { completionToastCopy, type RunningJobItem } from "@/lib/running-jobs";
import { cn } from "@/lib/utils";

const OUTCOME = {
  cancelled: { Glyph: Icon.close, tone: "bg-warning/10 text-warning" },
  completed: { Glyph: Icon.success, tone: "bg-success/10 text-success" },
  failed: { Glyph: Icon.warning, tone: "bg-destructive/10 text-destructive" },
};

export function JobCompletionToast({
  jobs,
  onView,
  onDismiss,
}: {
  jobs: RunningJobItem[];
  onView: (job: RunningJobItem) => void;
  onDismiss: () => void;
}) {
  const count = (status: string) => jobs.filter((job) => job.status === status).length;
  const [failed, cancelled] = [count("failed"), count("cancelled")];
  const { Glyph, tone } = OUTCOME[failed ? "failed" : cancelled ? "cancelled" : "completed"];
  const single = jobs.length === 1 ? completionToastCopy(jobs[0]) : null;
  const open = (job: RunningJobItem) => {
    onView(job);
    onDismiss();
  };
  return (
    <div className="flex w-full items-center gap-2" role="status">
      <span className={cn("grid size-7 shrink-0 place-items-center rounded-md", tone)}>
        <Glyph className="size-4" />
      </span>
      <div className="min-w-0 flex-1">
        <p className="text-xs font-medium leading-4">
          {single?.message ?? `${jobs.length} runs finished`}
        </p>
        <p className="mt-0.5 text-xs text-muted-foreground">
          {single?.description ??
            `${jobs.length - failed - cancelled} completed · ${failed} failed · ${cancelled} cancelled`}
        </p>
        {!single && (
          <div className="mt-2 flex flex-col gap-1">
            {jobs.map((job) => (
              <button
                className="truncate text-left text-xs text-muted-foreground hover:text-foreground"
                key={job.key}
                onClick={() => open(job)}
                type="button"
              >
                {job.title} · {job.status}
              </button>
            ))}
          </div>
        )}
      </div>
      {single && (
        <Button onClick={() => open(jobs[0])} size="xs" variant="secondary">
          Open
        </Button>
      )}
      <Button aria-label="Dismiss notification" onClick={onDismiss} size="icon-xs" variant="ghost">
        <Icon.close />
      </Button>
    </div>
  );
}

/** One toast per poll: a poll can finish several runs. Failures stay until dismissed. */
export function showJobCompletionToast(
  jobs: RunningJobItem[],
  onView: (job: RunningJobItem) => void
) {
  if (!jobs.length) return;
  toast.custom(
    (id) => <JobCompletionToast jobs={jobs} onDismiss={() => toast.dismiss(id)} onView={onView} />,
    {
      duration: jobs.some((job) => job.status === "failed") ? Infinity : 10_000,
      id: `finished:${jobs
        .map((job) => job.key)
        .sort()
        .join(":")}`,
    }
  );
}
