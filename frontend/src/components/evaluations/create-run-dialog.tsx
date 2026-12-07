import { type ReactNode, useState } from "react";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";

import api from "@/client";
import { JudgeModelSelect } from "@/components/evaluations/judge-model-select";
import { WARNING_SELECT } from "@/components/finetuning/train/context-checks";
import { Field } from "@/components/finetuning/train/field";
import { EvaluationStartButton } from "@/components/finetuning/train/start-button";
import { ModelOptionLabel } from "@/components/model-option-label";
import { NewComparison } from "@/components/model-workflows/decision-comparisons";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogBody,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog";
import { DismissibleAlert } from "@/components/ui/dismissible-alert";
import { Icon } from "@/components/ui/icons";
import { Input } from "@/components/ui/input";
import { SearchableSelect } from "@/components/ui/searchable-select";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { TooltipProvider } from "@/components/ui/tooltip";
import { useAuthContext } from "@/contexts/auth-context";
import {
  useEvalSetsQuery,
  useModelCatalogQuery,
  useProjectCapabilitiesQuery,
  useProjectDatasetsForEvalQuery,
} from "@/hooks/use-evaluations";
import { launchRecordedTab } from "@/lib/launched-tabs";
import { errorMessage } from "@/lib/notify";
import { cn } from "@/lib/utils";
import type { EvalRunCreateRequest, EvaluationContextRequestRequest } from "@/openapi";

export function CreateRunDialog({ projectId }: { projectId: string }) {
  const [open, setOpen] = useState(false);
  const [mode, setMode] = useState("generative");
  const { user } = useAuthContext();
  const queryClient = useQueryClient();
  const modeControl = (
    <Tabs onValueChange={setMode} value={mode}>
      <TabsList>
        <TabsTrigger value="generative">Generated responses</TabsTrigger>
        <TabsTrigger value="decision">Model probabilities</TabsTrigger>
      </TabsList>
    </Tabs>
  );
  return (
    <Dialog onOpenChange={setOpen} open={open}>
      <DialogTrigger asChild>
        <Button>
          <Icon.add />
          New evaluation
        </Button>
      </DialogTrigger>
      {open &&
        (mode === "decision" ? (
          <NewComparison
            modeControl={modeControl}
            onClose={() => setOpen(false)}
            onCreated={(id) => {
              setOpen(false);
              void queryClient.invalidateQueries({ queryKey: ["eval-runs"] });
              launchRecordedTab({
                jobKey: `native:${id}`,
                path: `/evaluations/runs/${id}`,
                search: { format: "decision", projectId },
                section: "/evaluations",
                title: "Evaluation",
                userId: user?.id,
              });
            }}
            projectId={projectId}
          />
        ) : (
          <CreateRunForm
            modeControl={modeControl}
            onClose={() => setOpen(false)}
            projectId={projectId}
          />
        ))}
    </Dialog>
  );
}

function CreateRunForm({
  projectId,
  onClose,
  modeControl,
}: {
  projectId: string;
  onClose: () => void;
  modeControl: ReactNode;
}) {
  const datasets = useProjectDatasetsForEvalQuery(projectId);
  const sets = useEvalSetsQuery(projectId);
  const catalog = useModelCatalogQuery();
  const capabilities = useProjectCapabilitiesQuery(projectId);
  const { user } = useAuthContext();
  const queryClient = useQueryClient();
  const [name, setName] = useState("");
  const [datasetId, setDatasetId] = useState("");
  const [evalSetId, setEvalSetId] = useState("");
  const [model, setModel] = useState("");
  const [judgeModel, setJudgeModel] = useState("");
  const [maxItems, setMaxItems] = useState(100);
  const dataset = datasets.data?.results.find((row) => row.id === datasetId);
  const evalSets = (sets.data?.results ?? []).filter(
    (row) =>
      row.project === projectId &&
      (row.criteria?.length ?? row.rows?.length ?? 0) > 0 &&
      (!dataset?.capability || !row.capability || row.capability === dataset.capability)
  );
  const evalSet = evalSets.find((row) => row.id === evalSetId);
  const targets: EvalRunCreateRequest["targets"] = model
    ? [{ label: model, mode: "generate", modelName: model }]
    : [];
  const preview = useQuery({
    enabled: !!dataset && !!evalSet && !!model,
    queryFn: () =>
      api.evalRuns.evalRunsContextCheckCreate({
        evaluationContextRequestRequest: {
          cell: dataset?.active,
          dataset: datasetId,
          evalSet: evalSetId,
          judgeModel: judgeModel as EvaluationContextRequestRequest["judgeModel"],
          project: projectId,
          targets,
        },
      }),
    queryKey: [
      "standalone-eval-context",
      projectId,
      datasetId,
      dataset?.updatedAt,
      evalSetId,
      evalSet?.updatedAt,
      model,
      judgeModel,
    ],
    retry: false,
    staleTime: 30_000,
  });
  // One key per dialog: a retry after a lost response returns the runs it already started.
  const [requestKey] = useState(() => crypto.randomUUID());
  const create = useMutation({
    mutationFn: () =>
      api.evalRuns.evalRunsCreate({
        evalRunCreateRequest: {
          cell: dataset?.active,
          dataset: datasetId,
          evalSet: evalSetId,
          judgeModel: judgeModel as EvalRunCreateRequest["judgeModel"],
          maxItems,
          name: name.trim(),
          project: projectId,
          requestKey,
          sampling: 1,
          targets,
        },
      }),
    onSuccess: (group) => {
      const run = group.runs[0];
      if (run)
        launchRecordedTab({
          jobKey: `eval:${run.id}`,
          path: `/evaluations/runs/${run.id}`,
          search: { projectId },
          section: "/evaluations",
          title: run.name?.trim() || "Eval run",
          userId: user?.id,
        });
      void queryClient.invalidateQueries({ queryKey: ["eval-runs"] });
      onClose();
    },
  });
  const checks = preview.data?.checks ?? [];
  const warnings = [
    ...new Set(
      checks
        .filter((check) => check.status === "warning")
        .map((check) => (check.role === "judge" ? `Judge · ${check.model}` : check.model))
    ),
  ];
  const generationWarning = checks.some(
    (check) => check.role === "generation" && check.status === "warning"
  );
  const ready =
    !!name.trim() &&
    !!dataset &&
    !!evalSet &&
    !!model &&
    Number.isInteger(maxItems) &&
    maxItems > 0 &&
    maxItems <= 100000;
  const loadError = datasets.error || sets.error || catalog.error;
  return (
    <DialogContent
      onEscapeKeyDown={(event) => {
        if (create.isPending) event.preventDefault();
      }}
      onInteractOutside={(event) => {
        if (create.isPending) event.preventDefault();
      }}
      showCloseButton={!create.isPending}
      size="lg"
    >
      <DialogHeader>
        <div>
          <DialogTitle>New evaluation</DialogTitle>
          <DialogDescription>
            Generate answers from an existing model and grade them against an eval set. No training.
          </DialogDescription>
        </div>
      </DialogHeader>
      <TooltipProvider>
        <DialogBody className="space-y-4">
          {modeControl}
          <fieldset className="grid min-w-0 gap-4 sm:grid-cols-2" disabled={create.isPending}>
            <Field className="sm:col-span-2" htmlFor="eval-run-name" label="Name">
              <Input
                id="eval-run-name"
                maxLength={255}
                onChange={(e) => setName(e.target.value)}
                placeholder="Evaluation name"
                value={name}
              />
            </Field>
            <Field label="Eval dataset">
              <SearchableSelect
                ariaLabel="Eval dataset"
                emptyMessage={
                  datasets.error ? (
                    "Couldn't load evaluation datasets."
                  ) : (
                    <>
                      No evaluation datasets in this project.{" "}
                      <Link
                        className="text-foreground underline underline-offset-2"
                        search={{ projectId }}
                        to="/datasets"
                      >
                        Open datasets
                      </Link>
                    </>
                  )
                }
                isLoading={
                  datasets.isPending || (datasets.isFetching && !datasets.data?.results.length)
                }
                onChange={(value) => {
                  setDatasetId(value);
                  setEvalSetId("");
                  setJudgeModel("");
                }}
                options={(datasets.data?.results ?? []).map((row) => ({
                  label: row.name,
                  value: row.id,
                }))}
                placeholder="Select dataset"
                triggerClassName="w-full"
                value={datasetId}
              />
              <p className="text-xs text-muted-foreground">Only evaluation datasets are listed.</p>
            </Field>
            <Field label="Model being tested">
              <SearchableSelect
                ariaLabel="Model being tested"
                isLoading={catalog.isPending}
                onChange={setModel}
                options={(catalog.data?.models ?? [])
                  .filter((row) => !row.id.includes(":batch"))
                  .map((row) => ({
                    label: row.name,
                    value: row.id,
                  }))}
                placeholder="Select model"
                renderOption={(option) => (
                  <ModelOptionLabel model={option.value} name={option.label} />
                )}
                triggerClassName={cn("w-full", generationWarning && WARNING_SELECT)}
                value={model}
              />
            </Field>
            <Field label="Eval set">
              <SearchableSelect
                ariaLabel="Eval set"
                isLoading={sets.isPending}
                onChange={(value) => {
                  setEvalSetId(value);
                  setJudgeModel("");
                }}
                options={evalSets.map((row) => ({
                  label: row.name,
                  tag: row.capability
                    ? capabilities.data?.results.find((cap) => cap.id === row.capability)?.name ||
                      "Capability set"
                    : "Project set",
                  value: row.id,
                }))}
                placeholder="Select eval set"
                triggerClassName="w-full"
                value={evalSetId}
              />
            </Field>
            <Field htmlFor="eval-max-items" label="Maximum samples">
              <Input
                id="eval-max-items"
                max={100000}
                min={1}
                onChange={(e) => setMaxItems(e.target.valueAsNumber)}
                type="number"
                value={Number.isNaN(maxItems) ? "" : maxItems}
              />
            </Field>
            <JudgeModelSelect
              checking={preview.isFetching}
              className="sm:col-start-1"
              disabled={!evalSet || create.isPending}
              onChange={setJudgeModel}
              report={preview.data}
              value={judgeModel}
            />
          </fieldset>
          <p className="text-xs text-muted-foreground">
            Context and judge-cost estimates cover the full dataset. This run uses up to{" "}
            {Number.isNaN(maxItems) ? "—" : maxItems.toLocaleString()} samples.
          </p>
          <DismissibleAlert
            error={
              loadError
                ? new Error(errorMessage(loadError, "Couldn't load evaluation options."))
                : null
            }
            variant="destructive"
          />
          <DismissibleAlert
            error={
              create.error
                ? new Error(errorMessage(create.error, "Couldn't start evaluation."))
                : null
            }
            variant="destructive"
          />
        </DialogBody>
      </TooltipProvider>
      <DialogFooter>
        <Button disabled={create.isPending} onClick={onClose} variant="secondary">
          Cancel
        </Button>
        <EvaluationStartButton
          disabled={!ready || create.isPending}
          label={create.isPending ? "Starting" : "Start evaluation"}
          onStart={() => create.mutate()}
          pending={create.isPending}
          warnings={warnings}
        />
      </DialogFooter>
    </DialogContent>
  );
}
