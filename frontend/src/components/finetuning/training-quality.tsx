import { useQuery } from "@tanstack/react-query";
import { AnimatePresence, motion, useReducedMotion } from "motion/react";

import { ChangeImpact } from "@/components/ai-components/change-impact";
import { Alert } from "@/components/ui/alert";
import { Card } from "@/components/ui/card";
import { LoadingState } from "@/components/ui/spinner";
import { errorMessage } from "@/lib/notify";
import { fetchTrainingMonitoring } from "./training-checks";
import { trainingRunSummary } from "./training-run-summary";

export function TrainingQuality(props: {
  jobId: string;
  status: string;
  terminal: boolean;
  objective?: string;
}) {
  const reduceMotion = useReducedMotion();
  const history = useQuery({
    queryFn: ({ signal }) => fetchTrainingMonitoring(props.jobId, signal),
    queryKey: ["training-validation-loss", props.jobId],
    refetchInterval: props.terminal ? false : 5000,
  });
  const selected = history.data?.checkpoints?.find(
    (checkpoint) =>
      checkpoint.key === history.data?.current?.selected_checkpoint &&
      checkpoint.selected &&
      checkpoint.state === "available" &&
      checkpoint.verification?.reload_verified === true
  );
  const finalCheck = selected?.identity
    ? history.data?.checks.find(
        (check) =>
          check.facts?.checkpoint_identity === selected.identity &&
          check.attempt === selected.attempt &&
          check.step === selected.step &&
          check.stream === "development"
      )
    : undefined;
  const summary = trainingRunSummary(
    history.data?.checks ?? [],
    props.status,
    props.objective,
    finalCheck
  );

  const metrics = summary.metrics ?? [];
  const assessment = history.isError
    ? { label: "Assessment unavailable", tone: "bg-muted text-muted-foreground" }
    : {
        label: summary.assessment!.label,
        tone:
          summary.assessment!.tone === "done"
            ? "bg-success/10 text-success"
            : summary.assessment!.tone === "warn"
              ? "bg-warning/10 text-warning"
              : "bg-muted text-muted-foreground",
      };
  return (
    <Card aria-label="Change impact" className="min-w-0 p-4">
      <div className="min-w-0 space-y-3">
        <h3 className="text-sm">Change impact</h3>
        <div
          aria-live="polite"
          className={`overflow-hidden rounded-md text-xs transition-colors duration-300 motion-reduce:transition-none ${assessment.tone}`}
        >
          <AnimatePresence initial={false} mode="wait">
            <motion.div
              animate={{ filter: "blur(0px)", opacity: 1 }}
              className="flex items-center justify-between gap-2 px-3 py-2.5"
              exit={{ filter: reduceMotion ? "none" : "blur(4px)", opacity: 0 }}
              initial={{ filter: reduceMotion ? "none" : "blur(4px)", opacity: 0 }}
              key={`${assessment.label}:${summary.trendLabel}`}
              transition={{ duration: reduceMotion ? 0 : 0.18 }}
            >
              <span>{assessment.label}</span>
              <span>{summary.trendLabel}</span>
            </motion.div>
          </AnimatePresence>
        </div>
        {history.isPending ? (
          <LoadingState label="Loading learning progress" />
        ) : history.error ? (
          <Alert variant="destructive">{errorMessage(history.error)}</Alert>
        ) : metrics.length ? (
          <>
            <ChangeImpact
              afterLabel={props.status === "succeeded" ? "Saved model" : "Latest"}
              beforeLabel="Starting model"
              inline
              metrics={metrics}
            />
            <p className="text-xs text-muted-foreground">Band: observed checkpoint range</p>
            <div className="space-y-2 break-words rounded-md bg-muted p-3 text-xs leading-relaxed text-muted-foreground">
              <p className="text-foreground">{summary.judgement}</p>
              <p>{summary.explanation}</p>
            </div>
          </>
        ) : (
          <p className="text-sm text-muted-foreground">No development measurements recorded.</p>
        )}
      </div>
    </Card>
  );
}
