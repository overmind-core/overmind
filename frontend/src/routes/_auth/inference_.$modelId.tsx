import { useState } from "react";

import { createFileRoute, useNavigate } from "@tanstack/react-router";

import { ModelLiveAction } from "@/components/finetuning/model-live-action";
import { ApiSnippetDialog } from "@/components/inference/api-snippet-dialog";
import { DedicatedDeploymentSection } from "@/components/inference/dedicated-deployment";
import {
  BaseModelCell,
  CapabilityChip,
  TrainingJobChip,
} from "@/components/inference/model-identity";
import { ModelPerformance } from "@/components/inference/model-performance";
import { ServingStatusIndicator } from "@/components/inference/serving-status";
import { DetailErrorState } from "@/components/route-error";
import {
  AlertDialog,
  AlertDialogBody,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible";
import { DateTime } from "@/components/ui/datetime";
import { EmptyState } from "@/components/ui/empty-state";
import { Icon } from "@/components/ui/icons";
import { Input } from "@/components/ui/input";
import { PageHeader } from "@/components/ui/page-header";
import { PageShell } from "@/components/ui/page-shell";
import { LoadingState } from "@/components/ui/spinner";
import { useFinetuningJobsQuery } from "@/hooks/use-finetuning";
import {
  downloadModelWeightsZip,
  useDeleteModelMutation,
  useDeployedModelQuery,
  useModelCheckpointsQuery,
  useModelLiveQuery,
  useRetryModelMutation,
} from "@/hooks/use-inference";
import { notify } from "@/lib/notify";
import { inferenceSearchSchema } from "@/lib/schemas";
import { PROSE } from "@/lib/typography";
import { cn } from "@/lib/utils";
import { retainWorkspaceTab } from "@/lib/workspace-navigation";
import type { DeployedModel } from "@/openapi";

export const Route = createFileRoute("/_auth/inference_/$modelId")({
  component: ModelDetailPage,
  search: { middlewares: [retainWorkspaceTab("/inference")] },
  // The list's schema, not the bare project one: zod strips undeclared keys, so
  // the filters and page must be declared here to survive the round trip out.
  validateSearch: inferenceSearchSchema,
});

function ModelDetailPage() {
  const { modelId } = Route.useParams();
  const { projectId } = Route.useSearch();
  const [snippetOpen, setSnippetOpen] = useState(false);

  const { data: model, isLoading, error, refetch } = useDeployedModelQuery(modelId);
  const [weightsOpen, setWeightsOpen] = useState(false);
  const checkpoints = useModelCheckpointsQuery(modelId, weightsOpen);
  const { data: live } = useModelLiveQuery(modelId, model?.status === "ready");

  // The copy-prompt path operates on the originating finetuning job.
  const { data: ftJobs } = useFinetuningJobsQuery(
    weightsOpen && model?.inferenceContract !== "decision" ? projectId : undefined
  );
  const jobs = ftJobs?.results?.filter((j) => j.id === model?.finetuningJobId) ?? [];

  const header = (
    <PageHeader
      className="flex-wrap"
      icon={
        <Icon.inferenceTitle
          aria-hidden
          className="size-6 shrink-0 [image-rendering:pixelated] invert"
        />
      }
      title={
        model ? (
          <span className="flex min-w-0 items-center gap-2.5">
            <span className="min-w-0 truncate">{model.modelId}</span>
            <CopyModelIdButton modelId={model.modelId} />
          </span>
        ) : (
          "Model"
        )
      }
    />
  );

  if (isLoading) {
    return (
      <PageShell header={<PageHeader title="Model" variant="workspace" />} variant="full">
        <LoadingState fullPage label="Loading model" />
      </PageShell>
    );
  }

  return (
    <PageShell header={header} variant="scroll">
      {error && (
        <DetailErrorState
          action={
            <Button onClick={() => void refetch()} size="sm" variant="secondary">
              <Icon.refresh />
              Retry
            </Button>
          }
          error={error}
          fallback="Couldn't load this model."
        />
      )}

      {model && (
        <div className="space-y-6">
          {["failed", "deleted", "archived"].includes(model.status) && model.finetuningJobId ? (
            <RedeployBanner model={model} />
          ) : null}
          {model.capabilityId && model.inferenceContract !== "decision" ? (
            <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
              <CapabilityChip
                capabilityId={model.capabilityId}
                capabilityName={model.capabilityName}
              />
              <span>Capability alias</span>
              <code>overmind/{model.capabilityId}</code>
              <CopyModelIdButton modelId={`overmind/${model.capabilityId}`} />
            </div>
          ) : null}
          <Card aria-label="Serverless endpoint" className="overflow-hidden">
            <div className="flex flex-wrap items-center justify-between gap-3 border-b border-border/70 px-4 py-2">
              <div className="flex items-center gap-3">
                <h2 className="text-sm font-medium">Serverless endpoint</h2>
                <ServingStatusIndicator live={live} status={model.status} />
              </div>
              <Button onClick={() => setSnippetOpen(true)} size="sm" variant="secondary">
                <Icon.terminal />
                Serverless API snippet
              </Button>
            </div>
          </Card>
          <DedicatedDeploymentSection model={model} projectId={projectId} />
          <ModelPerformance modelId={model.id} />
          <Disclosure onOpenChange={setWeightsOpen} title="Deployment details">
            <div className="space-y-5">
              <div className="grid grid-cols-2 gap-x-8 gap-y-4 lg:grid-cols-4">
                <LineageField label="Base model">
                  <BaseModelCell baseModelId={model.baseModelId} />
                </LineageField>
                <LineageField label="Training job">
                  {model.finetuningJobId ? (
                    <TrainingJobChip
                      baseModelId={model.baseModelId}
                      capabilityName={model.capabilityName}
                      jobId={model.finetuningJobId}
                      jobName={model.finetuningJobName}
                      projectId={projectId}
                    />
                  ) : (
                    "—"
                  )}
                </LineageField>
                <LineageField label="Context window">
                  {model.maxModelLen.toLocaleString()} tokens
                </LineageField>
                <LineageField label="GPU">{model.gpuType || "—"}</LineageField>
                <LineageField label="Output">
                  {model.inferenceContract === "decision" ? "Decision probabilities" : "Chat"}
                </LineageField>
                <LineageField label="Precision">{model.quantization || "—"}</LineageField>
                <LineageField label="Trained">
                  <DateTime value={model.trainedAt} />
                </LineageField>
                <LineageField label="Deployed">
                  <DateTime value={model.deployedAt ?? model.createdAt} />
                </LineageField>
              </div>
              <div className="-mx-4 space-y-3 border-t border-border/70 px-4 pt-4">
                <p className="text-sm font-medium">Weights & checkpoints</p>
                <WeightsContent
                  checkpoints={checkpoints}
                  deployedId={model.id}
                  modelId={model.modelId}
                />
              </div>
              {projectId && model.inferenceContract !== "decision" ? (
                <ModelLiveAction
                  capabilityId={model.capabilityId}
                  jobs={jobs}
                  model={model}
                  projectId={projectId}
                  promote
                />
              ) : null}
              <DangerZone id={model.id} modelId={model.modelId} />
            </div>
          </Disclosure>
          <ApiSnippetDialog
            capabilityId={model.inferenceContract === "decision" ? null : model.capabilityId}
            decisionDeploymentId={model.inferenceContract === "decision" ? model.id : undefined}
            modelId={model.modelId}
            onOpenChange={setSnippetOpen}
            open={snippetOpen}
            projectId={projectId}
            trainingJobId={model.finetuningJobId}
          />
        </div>
      )}
    </PageShell>
  );
}

/** Retry restarts from the checkpoint download and costs a full re-quantise,
 * so it stays an explicit action rather than an automatic one. */
function RedeployBanner({ model }: { model: DeployedModel }) {
  const retry = useRetryModelMutation();
  const failed = model.status === "failed";
  const archived = model.status === "archived";

  const redeploy = () =>
    retry.mutate(model.id, {
      onError: (e) => notify.error(e, failed ? "Couldn't retry deploy" : "Couldn't deploy model"),
      onSuccess: () =>
        notify.success("Deployment started", `${model.modelId} is being deployed again.`),
    });

  return (
    <div
      className={cn(
        "flex flex-wrap items-center justify-between gap-x-4 gap-y-3 rounded-md border px-4 py-3",
        "border-border bg-wash-raised"
      )}
    >
      <div className="min-w-0 flex-1">
        <p className="text-sm font-semibold">
          {failed ? "Deployment failed" : archived ? "Archived" : "Not deployed"}
        </p>
        <p className="text-sm leading-snug break-words text-muted-foreground">
          {failed
            ? model.errorMessage || "The deploy pipeline did not finish."
            : archived
              ? "The checkpoint is kept. Requests are refused until the model is redeployed."
              : "Weights are preserved. Deploy again to bring this model back online."}
        </p>
      </div>
      <Button className="shrink-0" disabled={retry.isPending} onClick={redeploy} size="sm">
        <Icon.refresh />
        {retry.isPending ? "Starting…" : failed ? "Retry" : archived ? "Redeploy" : "Deploy"}
      </Button>
    </div>
  );
}

function CopyModelIdButton({ modelId }: { modelId: string }) {
  const [copied, setCopied] = useState(false);
  const copy = () => {
    void navigator.clipboard.writeText(modelId).then(
      () => {
        setCopied(true);
        setTimeout(() => setCopied(false), 1500);
        notify.success("Copied model id");
      },
      () => notify.error("Could not copy")
    );
  };
  return (
    <button
      aria-label="Copy model id"
      className="shrink-0 rounded-sm p-1 text-muted-foreground transition-colors hover:bg-muted hover:text-foreground"
      onClick={copy}
      title={`Copy ${modelId}`}
      type="button"
    >
      {copied ? <Icon.success className="size-4 text-success" /> : <Icon.copy className="size-4" />}
    </button>
  );
}

function LineageField({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="flex min-w-0 flex-col items-start gap-1.5">
      <span className="text-xs font-medium text-muted-foreground">{label}</span>
      {children}
    </div>
  );
}

function WeightsContent({
  checkpoints,
  deployedId,
  modelId,
}: {
  checkpoints: ReturnType<typeof useModelCheckpointsQuery>;
  deployedId: string;
  modelId: string;
}) {
  const [zipping, setZipping] = useState(false);
  const files = checkpoints.data?.files ?? [];

  if (checkpoints.isLoading)
    return <LoadingState className="min-h-24" label="Loading checkpoints" />;
  if (checkpoints.error) {
    return (
      <EmptyState
        description={(checkpoints.error as Error).message}
        icon={Icon.download}
        size="section"
        title="Checkpoints unavailable"
      />
    );
  }
  if (!files.length) {
    return (
      <EmptyState
        description="No weight files available for this model."
        icon={Icon.download}
        size="section"
        title="No weights"
      />
    );
  }

  const handleZip = async () => {
    if (zipping) return;
    setZipping(true);
    try {
      const safe = modelId.replaceAll("/", "-");
      await downloadModelWeightsZip(deployedId, `${safe}-weights.zip`);
      notify.success("Weights download started");
    } catch (e) {
      notify.error(e, "Couldn't download weights");
    } finally {
      setZipping(false);
    }
  };

  return (
    <div className="flex flex-wrap items-center gap-3">
      <Button disabled={zipping} onClick={() => void handleZip()} size="sm">
        <Icon.download />
        {zipping ? "Preparing zip…" : "Download weights"}
      </Button>
      <span className="text-xs text-muted-foreground">
        Zip of adapter, config, and tokenizer files
      </span>
    </div>
  );
}

function Disclosure({
  title,
  defaultOpen = false,
  onOpenChange,
  children,
}: {
  title: string;
  defaultOpen?: boolean;
  onOpenChange?: (open: boolean) => void;
  children: React.ReactNode;
}) {
  const [open, setOpen] = useState(defaultOpen);
  const handleOpenChange = (next: boolean) => {
    setOpen(next);
    onOpenChange?.(next);
  };
  return (
    <Collapsible
      className="overflow-hidden rounded-md border border-border"
      onOpenChange={handleOpenChange}
      open={open}
    >
      <CollapsibleTrigger className="flex w-full items-center justify-between px-4 py-3 text-left transition-colors hover:bg-wash-raised">
        <span className="text-sm font-semibold">{title}</span>
        <Icon.chevronDown
          className={cn("size-4 text-muted-foreground transition-transform", open && "rotate-180")}
        />
      </CollapsibleTrigger>
      <CollapsibleContent className="border-t border-border/70 px-4 py-3">
        {children}
      </CollapsibleContent>
    </Collapsible>
  );
}

function DangerZone({ id, modelId }: { id: string; modelId: string }) {
  return (
    <div className="-mx-4 flex flex-wrap items-center justify-between gap-x-4 gap-y-3 border-t border-border/70 px-4 pt-4">
      <div className="min-w-0 flex-1">
        <p className="text-sm font-medium">Delete deployment</p>
        <p className={cn(PROSE, "text-xs leading-snug text-muted-foreground")}>
          Permanently delete this fine-tuned model and undeploy it. This cannot be undone.
        </p>
      </div>
      <DeleteModelButton id={id} modelId={modelId} />
    </div>
  );
}

function DeleteModelButton({ id, modelId }: { id: string; modelId: string }) {
  const [open, setOpen] = useState(false);
  const [confirm, setConfirm] = useState("");
  const navigate = useNavigate();
  const del = useDeleteModelMutation();
  const canDelete = confirm.trim() === modelId && !del.isPending;

  const handleDelete = () => {
    if (!canDelete) return;
    del.mutate(id, {
      onError: (e) => notify.error(e, "Couldn't delete model"),
      onSuccess: () => {
        setOpen(false);
        notify.success("Model deletion started", `${modelId} is being undeployed.`);
        navigate({ search: (prev) => prev, to: "/inference" });
      },
    });
  };

  return (
    <AlertDialog
      onOpenChange={(o) => {
        setOpen(o);
        if (!o) setConfirm("");
      }}
      open={open}
    >
      <Button
        className="shrink-0 text-destructive"
        onClick={() => setOpen(true)}
        size="sm"
        variant="secondary"
      >
        <Icon.delete className="size-3.5" />
        Delete model
      </Button>
      <AlertDialogContent>
        <AlertDialogHeader>
          <AlertDialogTitle>Delete this model?</AlertDialogTitle>
          <AlertDialogDescription>
            This permanently deletes your fine-tuned model and undeploys it.{" "}
            <span className="font-medium text-foreground">This cannot be undone.</span> In-flight
            requests to this model will start failing.
          </AlertDialogDescription>
        </AlertDialogHeader>
        <AlertDialogBody className="space-y-1.5">
          <p className="flex flex-wrap items-center gap-1.5 text-sm text-muted-foreground">
            Type
            <span className="font-mono text-xs text-foreground">{modelId}</span>
            <CopyModelIdButton modelId={modelId} />
            to confirm.
          </p>
          <Input
            autoComplete="off"
            onChange={(e) => setConfirm(e.target.value)}
            placeholder={modelId}
            value={confirm}
          />
        </AlertDialogBody>
        <AlertDialogFooter>
          <AlertDialogCancel>Cancel</AlertDialogCancel>
          <Button disabled={!canDelete} onClick={handleDelete} variant="destructive">
            {del.isPending ? "Deleting…" : "Delete model"}
          </Button>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  );
}
