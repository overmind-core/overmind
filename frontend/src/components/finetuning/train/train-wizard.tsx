import { useCallback, useEffect, useRef, useState } from "react";

import { CreditsRequiredAlert } from "@/components/billing/credits-required";
import { ModelsPanel } from "@/components/finetuning/train/models-panel";
import { SetupPanel } from "@/components/finetuning/train/setup-panel";
import { TrainingStartButton } from "@/components/finetuning/train/start-button";
import { TuningField } from "@/components/finetuning/train/tuning";
import { useTrainWizard } from "@/components/finetuning/train/use-train-wizard";
import { Alert } from "@/components/ui/alert";
import { Checkbox } from "@/components/ui/checkbox";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { CreditsAmount } from "@/components/ui/credits";
import {
  Dialog,
  DialogBody,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Icon } from "@/components/ui/icons";
import { Label } from "@/components/ui/label";
import { Progress } from "@/components/ui/progress";
import { Spinner } from "@/components/ui/spinner";
import { TooltipProvider } from "@/components/ui/tooltip";

interface CloseGuard {
  dirty: boolean;
  launching: boolean;
}

export function TrainingSetupStatus({ wizard }: { wizard: ReturnType<typeof useTrainWizard> }) {
  const checks: Array<{ label: string; state: "busy" | "done" | "warning" }> = [];
  if (wizard.datasetsQuery.isLoading || wizard.capabilitiesQuery.isLoading) {
    checks.push({ label: "Loading project training inputs", state: "busy" });
  }
  if (wizard.datasetId) {
    const trainRows = wizard.validation?.stats.trainExamples;
    const validationRows = wizard.validation?.stats.valExamples;
    checks.push({
      label:
        wizard.validating || !wizard.validation
          ? "Checking dataset format and validation split"
          : wizard.validation?.valid
            ? trainRows != null && validationRows != null
              ? `Dataset checked · ${trainRows.toLocaleString()} training rows · ${validationRows.toLocaleString()} validation rows`
              : "Dataset checked"
            : "Dataset needs attention",
      state:
        wizard.validating || !wizard.validation
          ? "busy"
          : wizard.validation.valid
            ? "done"
            : "warning",
    });
  }
  if (wizard.dataReady) {
    checks.push({
      label:
        wizard.recommendQuery.isFetching || (!wizard.rec && !wizard.recommendQuery.isError)
          ? "Checking model compatibility and recommendations"
          : wizard.recommendQuery.isError
            ? "Model recommendations unavailable"
            : `${wizard.candidates.length.toLocaleString()} compatible models found`,
      state:
        wizard.recommendQuery.isFetching || (!wizard.rec && !wizard.recommendQuery.isError)
          ? "busy"
          : wizard.recommendQuery.isError
            ? "warning"
            : "done",
    });
  }
  if (wizard.selectedDrafts.length > 0) {
    checks.push({
      label:
        wizard.estimatePendingCount > 0
          ? `Estimating cost and time for ${wizard.estimatePendingCount} ${wizard.estimatePendingCount === 1 ? "model" : "models"}`
          : wizard.totals.pricedCount === wizard.selectedDrafts.length
            ? `Cost estimates ready for ${wizard.selectedDrafts.length} ${wizard.selectedDrafts.length === 1 ? "model" : "models"}`
            : "Cost estimate unavailable for some models",
      state:
        wizard.estimatePendingCount > 0
          ? "busy"
          : wizard.totals.pricedCount === wizard.selectedDrafts.length
            ? "done"
            : "warning",
    });
  }
  if (
    wizard.evaluationEnabled &&
    !wizard.nativeDecision &&
    wizard.selectedDrafts.length > 0 &&
    wizard.evalDatasetId &&
    wizard.evalSetId
  ) {
    checks.push({
      label: wizard.contextQuery.isFetching
        ? "Checking evaluation context against selected models"
        : wizard.contextQuery.isError
          ? "Evaluation context check unavailable"
          : wizard.contextQuery.data
            ? "Evaluation context checked"
            : "Evaluation context check pending",
      state: wizard.contextQuery.isFetching
        ? "busy"
        : wizard.contextQuery.isError
          ? "warning"
          : wizard.contextQuery.data
            ? "done"
            : "busy",
    });
  }
  if (wizard.launching) {
    checks.push({
      label: `${wizard.launchCreated} / ${wizard.selectedDrafts.length} training ${wizard.selectedDrafts.length === 1 ? "run" : "runs"} created`,
      state: "busy",
    });
  }
  if (wizard.launchError && wizard.launchCreated > 0) {
    checks.push({
      label: `${wizard.launchCreated} training ${wizard.launchCreated === 1 ? "run was" : "runs were"} created before submission stopped`,
      state: "warning",
    });
  }
  if (checks.length === 0) return null;
  const busy = checks.some((check) => check.state === "busy");

  return (
    <div aria-live="polite" className="space-y-2 border-t border-border/70 py-4 text-xs">
      <p className="font-medium text-foreground">Setup status</p>
      {busy && (
        <Progress
          label={wizard.launching ? "Creating training runs" : "Checking training setup"}
          percent={
            wizard.launching && wizard.selectedDrafts.length > 0
              ? (100 * wizard.launchCreated) / wizard.selectedDrafts.length
              : null
          }
        />
      )}
      <ul className="space-y-1.5">
        {checks.map((check) => (
          <li className="flex items-center gap-2 text-muted-foreground" key={check.label}>
            {check.state === "busy" ? (
              <Spinner size="sm" />
            ) : check.state === "done" ? (
              <Icon.success className="size-3.5 text-success" />
            ) : (
              <Icon.warning className="size-3.5 text-warning" />
            )}
            <span>{check.label}</span>
          </li>
        ))}
      </ul>
    </div>
  );
}

export interface TrainWizardProps {
  open: boolean;
  projectId: string;
  groupId: string;
  initialCapabilityId?: string;
  initialDatasetId?: string;
  initialEvalDatasetId?: string;
  onLaunched: (groupId: string) => void;
  onCancel: () => void;
}

// Radix mounts `TrainWizardForm` only while the dialog is open, so every reopen
// starts clean and none of its queries run from the jobs list.
export function TrainWizard({ open, onCancel, ...props }: TrainWizardProps) {
  const guard = useRef<CloseGuard>({ dirty: false, launching: false });
  const [confirmDiscard, setConfirmDiscard] = useState(false);

  const onGuardChange = useCallback((next: CloseGuard) => {
    guard.current = next;
  }, []);

  const requestClose = () => {
    // Leaving mid-launch would hide a run that is already being created.
    if (guard.current.launching) return;
    if (guard.current.dirty) {
      setConfirmDiscard(true);
      return;
    }
    onCancel();
  };

  return (
    <Dialog
      onOpenChange={(next) => {
        if (!next) requestClose();
      }}
      open={open}
    >
      {/* Outside-click never dismisses: a stray click would discard a whole setup. */}
      <DialogContent onInteractOutside={(event) => event.preventDefault()} size="wizard">
        <TooltipProvider>
          <TrainWizardForm onGuardChange={onGuardChange} {...props} />
        </TooltipProvider>

        <ConfirmDialog
          confirmLabel="Discard"
          description="The capability, datasets and models you picked will be lost."
          destructive
          onConfirm={() => {
            setConfirmDiscard(false);
            onCancel();
          }}
          onOpenChange={setConfirmDiscard}
          open={confirmDiscard}
          title="Discard this training setup?"
        />
      </DialogContent>
    </Dialog>
  );
}

function TrainWizardForm({
  projectId,
  groupId,
  initialCapabilityId,
  initialDatasetId,
  initialEvalDatasetId,
  onLaunched,
  onGuardChange,
}: Omit<TrainWizardProps, "open" | "onCancel"> & {
  onGuardChange: (guard: CloseGuard) => void;
}) {
  const wizard = useTrainWizard({
    groupId,
    initialCapabilityId,
    initialDatasetId,
    initialEvalDatasetId,
    onLaunched,
    projectId,
  });
  const { dirty, launching, selectedDrafts, totals } = wizard;
  useEffect(() => {
    onGuardChange({ dirty, launching });
    return () => onGuardChange({ dirty: false, launching: false });
  }, [dirty, launching, onGuardChange]);

  return (
    <>
      <DialogHeader>
        <div className="flex flex-wrap items-baseline gap-x-4 gap-y-0.5">
          <DialogTitle>Train model</DialogTitle>
          <DialogDescription>Choose training data, model and evaluations.</DialogDescription>
        </div>
      </DialogHeader>
      <DialogBody className="flex flex-col gap-0">
        <section aria-label="Training data" className="pb-3 pt-5">
          <SetupPanel projectId={projectId} section="data" wizard={wizard} />
        </section>
        <TrainingSetupStatus wizard={wizard} />

        <section aria-labelledby="training-model-heading" className="space-y-3 pb-5 pt-0">
          <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
            <h3 className="text-base font-medium" id="training-model-heading">
              Model
            </h3>
            <p className="text-xs text-muted-foreground">
              Select a model and adjust its training settings.
            </p>
          </div>
          <ModelsPanel wizard={wizard} />
        </section>

        <section aria-labelledby="training-evaluation-heading" className="space-y-4 py-5">
          <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
            <Checkbox
              aria-label={
                wizard.nativeDecision ? "Run pre-training baseline evaluation" : "Run evaluations"
              }
              checked={
                wizard.nativeDecision ? wizard.preTrainingBaseline : wizard.evaluationEnabled
              }
              id="train-evaluation-enabled"
              onCheckedChange={(value) => {
                if (wizard.nativeDecision) wizard.setPreTrainingBaseline(value === true);
                else wizard.setEvaluationEnabled(value === true);
              }}
            />
            <h3 className="text-base font-medium" id="training-evaluation-heading">
              <Label
                className="cursor-pointer text-base font-medium"
                htmlFor="train-evaluation-enabled"
              >
                Evaluation
              </Label>
            </h3>
            <p className="ml-1 text-xs text-muted-foreground">
              {wizard.nativeDecision
                ? "Measure base-model performance before training."
                : "Measure model performance on an evaluation dataset."}
            </p>
          </div>
          {(wizard.evaluationEnabled || wizard.nativeDecision) && (
            <SetupPanel projectId={projectId} section="evaluation" wizard={wizard} />
          )}
        </section>

        {wizard.catalog.backend === "modal" && (
          <section aria-label="Execution limits" className="grid gap-4 py-5 sm:grid-cols-2">
            <TuningField
              id="training-execution-budget"
              label="Execution allowance per model ($)"
              max={1000000}
              min={1}
              onCommit={wizard.setExecutionBudget}
              value={wizard.executionBudget}
            />
            <TuningField
              id="training-execution-hours"
              label="Maximum duration (hours)"
              max={24}
              min={0.05}
              onCommit={wizard.setExecutionHours}
              value={wizard.executionHours}
            />
            <p className="text-xs text-muted-foreground sm:col-span-2">
              The agent authors, checks and monitors each run. Compute leases are capped using
              current rates; storage and provider adjustments are excluded.
            </p>
          </section>
        )}
        <CreditsRequiredAlert action="start a training run" />

        {wizard.launchError && (
          <Alert variant="destructive">
            <Icon.warning className="size-4 shrink-0" />
            <span className="text-sm">{wizard.launchError}</span>
          </Alert>
        )}
      </DialogBody>

      <DialogFooter className="justify-between gap-3">
        <p className="flex items-center gap-1.5 text-sm text-muted-foreground">
          {selectedDrafts.length > 0 && (
            <>
              <span>
                {selectedDrafts.length} {selectedDrafts.length === 1 ? "model" : "models"} ·
              </span>
              <span className="font-mono tabular-nums text-foreground">
                {totals.pricedCount === selectedDrafts.length ? (
                  <CreditsAmount usd={totals.usd} />
                ) : (
                  "No published price"
                )}
              </span>
              {totals.longest && <span>· ~{totals.longest}</span>}
            </>
          )}
        </p>
        <TrainingStartButton wizard={wizard} />
      </DialogFooter>
    </>
  );
}
