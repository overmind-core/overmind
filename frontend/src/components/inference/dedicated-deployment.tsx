import { type ReactNode, useState } from "react";

import { ApiSnippetDialog } from "@/components/inference/api-snippet-dialog";
import { DedicatedStartupProgress } from "@/components/inference/dedicated-startup";
import { EndpointStatus } from "@/components/inference/serving-status";
import { ModelProviderChip } from "@/components/model-provider-chip";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import {
  Dialog,
  DialogBody,
  DialogContent,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog";
import { Icon } from "@/components/ui/icons";
import { Input } from "@/components/ui/input";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Spinner } from "@/components/ui/spinner";
import { Switch } from "@/components/ui/switch";
import { useCommercialBilling, useCredits } from "@/hooks/use-billing-account";
import {
  useDedicatedDeploymentQuery,
  useDedicatedGpusQuery,
  useStartDedicatedMutation,
  useStopDedicatedMutation,
  useUpdateDedicatedMutation,
} from "@/hooks/use-inference";
import { notify } from "@/lib/notify";
import { usdToOvermindCredits } from "@/lib/utils";
import type { DedicatedDeployment, DedicatedGpu, DeployedModel } from "@/openapi";

export const STATUS_LABEL: Record<string, string> = {
  deploying: "Deploying",
  failed: "Failed",
  offline: "Offline",
  online: "Online",
  shutting_down: "Shutting down",
  warming: "Warming up",
};

export const STATUS_TONE = {
  deploying: "default",
  failed: "error",
  offline: "neutral",
  online: "success",
  shutting_down: "warning",
  warming: "default",
} as const;

const ACTIVE = new Set(["deploying", "warming", "online", "shutting_down"]);
const STARTING = new Set(["deploying", "warming"]);
const MAX_REPLICAS = 8;
const MIN_IDLE_SECONDS = 300;
const MAX_IDLE_SECONDS = 24 * 60 * 60;

export function DedicatedStatusBadge({ status }: { status: string }) {
  return (
    <Badge
      className="gap-1.5 border-transparent font-normal"
      size="chip"
      variant={STATUS_TONE[status as keyof typeof STATUS_TONE] ?? "neutral"}
    >
      {STARTING.has(status) ? <Spinner className="text-current" size="sm" /> : null}
      {STATUS_LABEL[status] ?? status}
    </Badge>
  );
}

function speed(gpu: DedicatedGpu, decision: boolean): string {
  if (decision) {
    return gpu.latencyMsP50 == null ? "Unmeasured" : `${Math.round(gpu.latencyMsP50)} ms`;
  }
  if (gpu.ttftMsP50 == null || gpu.tokensPerSecondP50 == null) return "Unmeasured";
  const first = Math.round(gpu.ttftMsP50);
  const rate = Math.round(gpu.tokensPerSecondP50);
  return `${first} ms to first token, ${rate} tokens/sec`;
}

const dollars = (credits: number) =>
  new Intl.NumberFormat("en-US", { currency: "USD", style: "currency" }).format(credits / 100);

function price(credits: string | null | undefined): string {
  return credits == null ? "Price unavailable" : `${dollars(Number(credits))}/hour per GPU`;
}

function digits(raw: string): string {
  return raw.replace(/\D/g, "").replace(/^0+(?=\d)/, "");
}

function whole(raw: string): number | null {
  return /^\d+$/.test(raw) ? Number(raw) : null;
}

function configProblem(
  minimum: number | null,
  maximum: number | null,
  idleSeconds: number | null,
  scaleToZero: boolean
): string | null {
  if (!scaleToZero && (minimum == null || minimum < 1 || minimum > MAX_REPLICAS)) {
    return `Min replicas must be 1–${MAX_REPLICAS}`;
  }
  if (maximum == null || maximum < 1 || maximum > MAX_REPLICAS) {
    return `Max replicas must be 1–${MAX_REPLICAS}`;
  }
  if (minimum != null && minimum > maximum) return "Minimum replicas exceeds maximum";
  if (idleSeconds == null || idleSeconds < MIN_IDLE_SECONDS || idleSeconds > MAX_IDLE_SECONDS) {
    return `Idle timeout must be ${MIN_IDLE_SECONDS}–${MAX_IDLE_SECONDS.toLocaleString("en-US")} seconds`;
  }
  return null;
}

function hourShortfall(balance: number, floor: number): string {
  return `${dollars(balance)} available is less than one hour at this minimum (${dollars(floor)}/hour).`;
}

export function DedicatedDeploymentSection({
  model,
  projectId,
  render,
}: {
  model: DeployedModel;
  projectId?: string;
  render?: (
    controls: ReactNode,
    deployment: DedicatedDeployment | null,
    loading: boolean,
    error: boolean
  ) => ReactNode;
}) {
  const [open, setOpen] = useState(false);
  const [snippetOpen, setSnippetOpen] = useState(false);
  const [confirmStart, setConfirmStart] = useState(false);
  const [confirmStop, setConfirmStop] = useState(false);
  const start = useStartDedicatedMutation(model.id);
  const stop = useStopDedicatedMutation(model.id);
  const ready = model.status === "ready";
  const deployment = useDedicatedDeploymentQuery(model.id, true);
  const gpus = useDedicatedGpusQuery(model.id, ready && (open || confirmStart));
  const row = deployment.data ?? null;
  const canConfigure =
    ready && deployment.isFetched && !!gpus.data?.length && row?.status !== "shutting_down";
  const startRate = gpus.data?.find((gpu) => gpu.gpuType === row?.gpuType)?.creditsPerGpuHour;
  const active = row != null && ACTIVE.has(row.status ?? "");
  const stopping = row?.status === "shutting_down";
  const pending = start.isPending || stop.isPending;
  const stopDeployment = () => {
    if (!row || !active || stopping || pending || deployment.error) return;
    stop.mutate(undefined, {
      onError: (error) => notify.error(error, "Couldn't stop the deployment"),
      onSuccess: () => setConfirmStop(false),
    });
  };
  const startDeployment = () => {
    if (!row || !ready) return;
    start.mutate(
      {
        gpuType: row.gpuType,
        idleShutdownSeconds: row.idleShutdownSeconds ?? 900,
        maxReplicas: row.maxReplicas ?? 1,
        minReplicas: row.scaleToZero ? 0 : Math.max(1, row.minReplicas ?? 1),
        scaleToZero: row.scaleToZero ?? false,
      },
      { onError: (error) => notify.error(error, "Couldn't start the deployment") }
    );
  };
  const controls =
    ready || row ? (
      <div
        className={
          render ? "inline-flex shrink-0 items-center" : "inline-flex shrink-0 items-center gap-2"
        }
      >
        {row && !render ? (
          <Button
            aria-label="Dedicated API snippet"
            onClick={() => setSnippetOpen(true)}
            size="sm"
            variant="secondary"
          >
            <Icon.terminal />
            <span className="hidden lg:inline">Dedicated API snippet</span>
          </Button>
        ) : null}
        <div aria-label="GPU controls" className="inline-flex shrink-0 items-center" role="group">
          <DialogTrigger asChild>
            <Button
              className={
                render
                  ? `rounded-l-none border-l-border ${row ? "rounded-r-none" : ""}`
                  : row
                    ? "rounded-r-none"
                    : undefined
              }
              disabled={!ready || stopping || pending || deployment.isLoading || !!deployment.error}
              size="sm"
              variant="secondary"
            >
              {render && !row ? "Configure" : "Configure GPU"}
            </Button>
          </DialogTrigger>
          {row ? (
            active ? (
              <Popover onOpenChange={setConfirmStop} open={confirmStop}>
                <PopoverTrigger asChild>
                  <Button
                    className="rounded-l-none border-l-border"
                    disabled={stopping || pending || !!deployment.error}
                    size="sm"
                    variant="destructive"
                  >
                    {stopping || stop.isPending ? <Spinner size="sm" /> : <Icon.stop />}
                    {stopping || stop.isPending ? "Stopping" : "Stop"}
                  </Button>
                </PopoverTrigger>
                <PopoverContent
                  align="end"
                  aria-label="Stop dedicated inference"
                  className="w-72 space-y-3 p-4"
                >
                  <p className="text-sm font-medium">Stop dedicated inference?</p>
                  <p className="text-xs text-muted-foreground">
                    Dedicated replicas will shut down.
                  </p>
                  <div className="flex justify-end gap-2">
                    <Button onClick={() => setConfirmStop(false)} size="sm" variant="secondary">
                      Cancel
                    </Button>
                    <Button
                      disabled={pending || stopping || !active || !!deployment.error}
                      onClick={stopDeployment}
                      size="sm"
                      variant="destructive"
                    >
                      {stop.isPending ? <Spinner size="sm" /> : <Icon.stop />}
                      {stop.isPending ? "Stopping" : "Stop dedicated"}
                    </Button>
                  </div>
                </PopoverContent>
              </Popover>
            ) : (
              <Button
                className="rounded-l-none border-l-border"
                disabled={!ready || pending || !!deployment.error}
                onClick={() => setConfirmStart(true)}
                size="sm"
                variant="secondary"
              >
                {start.isPending ? <Spinner size="sm" /> : <Icon.play />}
                {start.isPending ? "Starting" : "Start"}
              </Button>
            )
          ) : null}
        </div>
      </div>
    ) : null;
  return (
    <>
      <Dialog onOpenChange={setOpen} open={open}>
        {render ? (
          render(controls, row, deployment.isLoading, !!deployment.error)
        ) : (
          <Card aria-label="Dedicated endpoint" className="overflow-hidden">
            <div className="flex items-center justify-between gap-3 border-b border-border/70 px-4 py-2">
              <div className="flex shrink-0 items-center gap-3">
                <h2 className="text-sm font-medium">Dedicated endpoint</h2>
                {row && STARTING.has(row.status ?? "") ? null : (
                  <EndpointStatus
                    label={
                      deployment.isLoading
                        ? "Loading"
                        : deployment.error
                          ? "Unavailable"
                          : row
                            ? STATUS_LABEL[row.status ?? "offline"]
                            : "Not deployed"
                    }
                    state={
                      deployment.error || row?.status === "failed"
                        ? "error"
                        : deployment.isLoading || (active && row?.status !== "online")
                          ? "busy"
                          : row?.status === "online"
                            ? "online"
                            : "offline"
                    }
                  />
                )}
              </div>
              {row && STARTING.has(row.status ?? "") ? (
                <DedicatedStartupProgress row={row} />
              ) : null}
              {controls}
            </div>
            <div className="px-4 py-3">
              {deployment.isLoading ? (
                <p className="text-sm text-muted-foreground">Loading deployment</p>
              ) : deployment.error ? (
                <p className="text-sm text-muted-foreground">Could not load deployment</p>
              ) : row ? (
                <DeploymentStatus row={row} />
              ) : (
                <p className="text-sm text-muted-foreground">No dedicated GPU deployed</p>
              )}
            </div>
          </Card>
        )}
        <DialogContent showCloseButton={false} size="md">
          <DialogTitle className="sr-only">Configure GPU for {model.modelId}</DialogTitle>
          <DialogBody className="space-y-5">
            {gpus.isLoading || deployment.isLoading ? (
              <p className="text-sm text-muted-foreground">Loading GPUs</p>
            ) : null}
            {gpus.error ? (
              <p className="text-sm text-muted-foreground">GPU options could not load</p>
            ) : null}
            {canConfigure && gpus.data ? (
              <GpuMenu
                decision={model.inferenceContract === "decision"}
                gpus={gpus.data}
                model={model}
                onCancel={() => setOpen(false)}
                onDone={() => setOpen(false)}
                row={row}
              />
            ) : null}
            {!canConfigure && (
              <>
                {gpus.data?.length === 0 && (
                  <p className="text-sm text-muted-foreground">No GPU fits this model.</p>
                )}
                <div className="flex justify-end">
                  <Button onClick={() => setOpen(false)} size="sm" variant="secondary">
                    Cancel
                  </Button>
                </div>
              </>
            )}
          </DialogBody>
        </DialogContent>
      </Dialog>
      {row ? (
        <ConfirmDialog
          confirmDisabled={startRate == null}
          confirmLabel="Start"
          description={
            gpus.isLoading
              ? `${row.gpuType} · Loading the current rate`
              : startRate == null
                ? `${row.gpuType} · The current rate is unavailable, so the endpoint cannot start.`
                : `${row.gpuType} · ${price(startRate)} while replicas run.`
          }
          error={gpus.error}
          isPending={gpus.isLoading}
          onConfirm={startDeployment}
          onOpenChange={setConfirmStart}
          open={confirmStart}
          title="Start dedicated endpoint"
        />
      ) : null}
      {row ? (
        <ApiSnippetDialog
          capabilityId={null}
          decisionDeploymentId={model.inferenceContract === "decision" ? model.id : undefined}
          modelId={row.modelId}
          onOpenChange={setSnippetOpen}
          open={snippetOpen}
          projectId={projectId}
          trainingJobId={model.finetuningJobId}
        />
      ) : null}
    </>
  );
}

function DeploymentStatus({ row }: { row: DedicatedDeployment }) {
  return (
    <div className="space-y-3">
      <dl className="grid grid-cols-2 gap-x-6 gap-y-3 lg:grid-cols-4">
        {[
          ["GPU", row.gpuType],
          [
            "Replicas",
            `${row.runningReplicas ?? "—"} running · ${row.minReplicas ?? "—"}–${row.maxReplicas ?? "—"} configured`,
          ],
          [
            "Idle timeout",
            `${row.idleShutdownSeconds == null ? "—" : `${row.idleShutdownSeconds}s`}${row.scaleToZero ? " · scales to zero" : ""}`,
          ],
          ["Rate", price(row.creditsPerGpuHour)],
        ].map(([label, value]) => (
          <div className="space-y-1" key={label}>
            <dt className="text-xs text-muted-foreground">{label}</dt>
            <dd className="text-sm">{value}</dd>
          </div>
        ))}
      </dl>
      {row.errorMessage ? (
        <p className="text-sm text-muted-foreground">{row.errorMessage}</p>
      ) : null}
    </div>
  );
}

function GpuMenu({
  decision,
  gpus,
  model,
  onCancel,
  onDone,
  row,
}: {
  decision: boolean;
  gpus: DedicatedGpu[];
  model: DeployedModel;
  onCancel: () => void;
  onDone: () => void;
  row: DedicatedDeployment | null;
}) {
  const [gpuType, setGpuType] = useState(row?.gpuType || gpus[0]?.gpuType || "");
  const [minReplicas, setMinReplicas] = useState(String(Math.max(1, row?.minReplicas ?? 1)));
  const [maxReplicas, setMaxReplicas] = useState(String(row?.maxReplicas ?? 1));
  const [scaleToZero, setScaleToZero] = useState(row?.scaleToZero ?? false);
  const [idleSeconds, setIdleSeconds] = useState(String(row?.idleShutdownSeconds ?? 900));
  const [syncedId, setSyncedId] = useState(row?.id ?? null);
  if (row && syncedId !== row.id) {
    setSyncedId(row.id);
    setGpuType(row.gpuType);
    setMinReplicas(String(Math.max(1, row.minReplicas ?? 1)));
    setMaxReplicas(String(row.maxReplicas ?? 1));
    setScaleToZero(row.scaleToZero ?? false);
    setIdleSeconds(String(row.idleShutdownSeconds ?? 900));
  }
  const start = useStartDedicatedMutation(model.id);
  const update = useUpdateDedicatedMutation(model.id);
  const pending = start.isPending || update.isPending;
  const active = row != null && ACTIVE.has(row.status ?? "");
  const { enabled: commercialBilling } = useCommercialBilling();
  const { balanceUsd } = useCredits();

  const selected = gpus.find((gpu) => gpu.gpuType === gpuType);
  const credits = selected?.creditsPerGpuHour == null ? null : Number(selected.creditsPerGpuHour);
  const minCount = whole(minReplicas);
  const maxCount = whole(maxReplicas);
  const idleCount = whole(idleSeconds);
  const minimum = scaleToZero ? 0 : minCount;
  const body = {
    gpuType,
    idleShutdownSeconds: idleCount ?? 0,
    maxReplicas: maxCount ?? 0,
    minReplicas: minimum ?? 0,
    scaleToZero,
  };
  const problem = configProblem(minimum, maxCount, idleCount, scaleToZero);
  const invalid = !gpuType || credits == null || problem != null;
  const balanceCredits = balanceUsd == null ? null : usdToOvermindCredits(balanceUsd);
  const floorCredits = credits != null && minimum != null ? Math.round(minimum * credits) : null;
  const hourWarning =
    commercialBilling &&
    balanceCredits != null &&
    floorCredits != null &&
    minimum != null &&
    minimum > 0 &&
    floorCredits > balanceCredits
      ? hourShortfall(balanceCredits, floorCredits)
      : null;

  const submit = () => {
    const options = {
      onError: (error: unknown) =>
        notify.error(
          error,
          active ? "Couldn't update the deployment" : "Couldn't start the deployment"
        ),
      onSuccess: onDone,
    };
    if (active) update.mutate(body, options);
    else start.mutate(body, options);
  };

  return (
    <div className="space-y-5">
      <div className="space-y-4">
        <div className="grid grid-cols-[minmax(0,1fr)_8rem] items-center gap-4 sm:grid-cols-[minmax(0,1fr)_12rem]">
          <div className="min-w-0">
            <label className="text-sm" htmlFor="dedicated-gpu">
              GPU
            </label>
            {selected && speed(selected, decision) !== "Unmeasured" ? (
              <p className="text-xs text-muted-foreground">{speed(selected, decision)}</p>
            ) : null}
          </div>
          <Select onValueChange={setGpuType} value={gpuType}>
            <SelectTrigger aria-label="GPU" className="w-full border-0 bg-muted" id="dedicated-gpu">
              <SelectValue>{gpuType}</SelectValue>
            </SelectTrigger>
            <SelectContent>
              {gpus.map((gpu) => (
                <SelectItem key={gpu.gpuType} value={gpu.gpuType}>
                  {gpu.gpuType} · {price(gpu.creditsPerGpuHour)}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        </div>
        <div className="grid grid-cols-[minmax(0,1fr)_8rem] items-center gap-4 sm:grid-cols-[minmax(0,1fr)_12rem]">
          <div className="min-w-0 text-sm">
            <label htmlFor="dedicated-min-replicas">Min replicas</label>
            <p className="text-xs text-muted-foreground">GPUs kept running.</p>
          </div>
          <Input
            className="w-full border-0 bg-muted text-right"
            disabled={scaleToZero}
            id="dedicated-min-replicas"
            inputMode="numeric"
            onChange={(event) => setMinReplicas(digits(event.target.value))}
            value={scaleToZero ? "0" : minReplicas}
          />
        </div>
        <div className="grid grid-cols-[minmax(0,1fr)_8rem] items-center gap-4 sm:grid-cols-[minmax(0,1fr)_12rem]">
          <div className="min-w-0 text-sm">
            <label htmlFor="dedicated-max-replicas">Max replicas</label>
            <p className="text-xs text-muted-foreground">Most GPUs this deployment can start.</p>
          </div>
          <Input
            className="w-full border-0 bg-muted text-right"
            id="dedicated-max-replicas"
            inputMode="numeric"
            onChange={(event) => setMaxReplicas(digits(event.target.value))}
            value={maxReplicas}
          />
        </div>
        <div className="grid grid-cols-[minmax(0,1fr)_8rem] items-center gap-4 sm:grid-cols-[minmax(0,1fr)_12rem]">
          <div className="min-w-0 text-sm">
            <label htmlFor="dedicated-idle-seconds">Idle timeout (seconds)</label>
            <p className="text-xs text-muted-foreground">Extra GPUs stop after no requests.</p>
          </div>
          <Input
            className="w-full border-0 bg-muted text-right"
            id="dedicated-idle-seconds"
            inputMode="numeric"
            onChange={(event) => setIdleSeconds(digits(event.target.value))}
            value={idleSeconds}
          />
        </div>
        <div className="grid grid-cols-[minmax(0,1fr)_8rem] items-center gap-4 text-sm sm:grid-cols-[minmax(0,1fr)_12rem]">
          <div className="min-w-0">
            <label htmlFor="dedicated-scale-zero">Scale to zero</label>
            <p className="text-xs text-muted-foreground">Stop all GPUs when idle.</p>
          </div>
          <Switch
            checked={scaleToZero}
            className="justify-self-end"
            id="dedicated-scale-zero"
            onCheckedChange={(checked) => setScaleToZero(checked === true)}
          />
        </div>
      </div>
      <div className="flex min-w-0 items-center justify-between gap-3 pt-2">
        {problem ? (
          <p className="text-sm text-warning">{problem}</p>
        ) : credits != null && minimum != null && maxCount != null ? (
          <div className="flex min-w-0 items-center gap-2 overflow-x-auto whitespace-nowrap text-sm">
            <ModelProviderChip
              className="max-w-40 shrink-0"
              compact
              model={model.baseModelId || model.modelId}
              showProviderName={false}
            />
            <span className="shrink-0 text-muted-foreground">+</span>
            <Badge
              className="shrink-0 border-border bg-wash-raised font-normal text-foreground"
              size="chip"
              variant="outline"
            >
              {gpuType} × {minimum === maxCount ? minimum : `${minimum}–${maxCount}`}
            </Badge>
            <span className="shrink-0 text-muted-foreground">=</span>
            <span className="shrink-0 tabular-nums">
              {dollars(minimum * credits)}
              {minimum !== maxCount ? `–${dollars(maxCount * credits)}` : ""}/hour
            </span>
          </div>
        ) : (
          <p className="text-sm">Price unavailable</p>
        )}
        <div className="flex shrink-0 items-center gap-2">
          <Button disabled={pending} onClick={onCancel} size="sm" variant="secondary">
            Cancel
          </Button>
          <Button disabled={invalid || pending} onClick={submit} size="sm">
            <Icon.play />
            {pending ? "Saving" : active ? "Update" : "Deploy"}
          </Button>
        </div>
      </div>
      {hourWarning ? <p className="text-sm text-warning">{hourWarning}</p> : null}
    </div>
  );
}
