// @vitest-environment jsdom
// covers: measured-facts
import type { ReactNode } from "react";

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  createMemoryHistory,
  createRootRoute,
  createRouter,
  RouterContextProvider,
} from "@tanstack/react-router";
import {
  cleanup,
  fireEvent,
  render as renderComponent,
  screen,
  within,
} from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import apiClient from "@/client";
import type { ExperimentSnapshot } from "@/components/finetuning/job-snapshot";
import { buildExperimentSnapshot } from "@/components/finetuning/job-snapshot";
import type { LossCurveData } from "@/hooks/use-finetuning";
import type { DeployedModelsQueryParams } from "@/hooks/use-inference";
import { ApiError } from "@/lib/api-error";
import {
  stageDetailLine,
  stageLabel,
  stageStatusLine,
  trainingSetupMeasurement,
  trainingSetupStage,
} from "@/lib/finetuning-progress";
import type { FinetuningJobList, NativeEvaluation, TrainingExperiment } from "@/openapi";

const CAPABILITY_ID = "00000000-0000-4000-8000-000000000010";
const PROJECT_ID = "00000000-0000-4000-8000-000000000001";
const SERVING_ID = "ft:job-a:9f3c";

function render(children: ReactNode) {
  const router = createRouter({ history: createMemoryHistory(), routeTree: createRootRoute() });
  return renderComponent(<RouterContextProvider router={router}>{children}</RouterContextProvider>);
}

/** This run's deployment is the oldest of 30, so no default-sized project page
 *  can contain it. */
const DEPLOYED = [
  ...Array.from({ length: 29 }, (_, i) => ({
    capabilityId: "other-capability",
    id: `dm-${i}`,
    modelId: `ft:other-${i}`,
  })),
  { capabilityId: CAPABILITY_ID, id: "dm-target", modelId: SERVING_ID },
];

/** Mirrors the endpoint: scope server-side, then cut one page. */
const serverPage = ({ capability, pageSize }: DeployedModelsQueryParams) => {
  const scoped = capability ? DEPLOYED.filter((m) => m.capabilityId === capability) : DEPLOYED;
  return { count: scoped.length, results: scoped.slice(0, pageSize ?? 25) };
};

const mocks = vi.hoisted(() => ({
  deployedParams: vi.fn(),
  detailJob: null as Record<string, unknown> | null,
  monitoring: vi.fn().mockResolvedValue({ checks: [], nextOffset: null }),
  trainingAgent: { controls: [], reviews: [], unavailable: null } as Record<string, unknown>,
}));

vi.mock("@/hooks/use-inference", () => ({
  useDeployedModelsQuery: (params: DeployedModelsQueryParams) => {
    mocks.deployedParams(params);
    return { data: serverPage(params) };
  },
}));

vi.mock("@/hooks/use-finetuning", () => ({
  useCancelFinetuningJobMutation: () => ({ isPending: false, mutate: vi.fn() }),
  useFinetuningJobQuery: () => ({ data: mocks.detailJob ?? job, error: null }),
  useFinetuningRunJobsQuery: () => ({ data: [job], isLoading: false }),
  useProjectDatasetsQuery: () => ({ data: { count: 0, results: [] } }),
  useRetryFinetuningJobMutation: () => ({ isPending: false, mutate: vi.fn() }),
}));

vi.mock("@/client", () => ({
  default: {
    finetuningJobs: {
      finetuningJobsLiveProgressRetrieveRaw: vi.fn(),
      finetuningJobsLossCurvesRetrieve: vi.fn().mockResolvedValue({}),
      finetuningJobsMonitoringRetrieve: mocks.monitoring,
      finetuningJobsTrainingAgentRetrieve: vi
        .fn()
        .mockImplementation(async () => mocks.trainingAgent),
    },
    nativeEvaluations: {
      nativeEvaluationsRetrieve: vi.fn().mockResolvedValue(null),
    },
    trainingExperiments: {
      trainingExperimentsRetrieve: vi
        .fn()
        .mockResolvedValue({ evaluation: null, state: "training" }),
    },
  },
}));

vi.mock("@/components/finetuning/judge-eval-table", () => ({
  classMetricsSourceLabel: () => "",
  JudgeEvalTableRow: ({
    deployedUuidByServingId,
    row,
    snapshots,
  }: {
    deployedUuidByServingId: Map<string, string>;
    row: { model_id: string };
    snapshots: ExperimentSnapshot[];
  }) => (
    <tr>
      <td
        data-deployed-uuid={deployedUuidByServingId.get(row.model_id) ?? ""}
        data-experiments={snapshots.length}
        data-testid="row"
      />
    </tr>
  ),
  latestClassMetricsOf: () => null,
}));

// The production action fetches the capability; it has its own tests.
vi.mock("@/components/finetuning/model-live-action", () => ({
  ModelLiveAction: ({ children }: { children: ReactNode }) => <>{children}</>,
}));

// The @lobehub icon ESM subpaths behind the provider logo don't resolve under
// vitest's node resolver.
vi.mock("@/components/model-provider-chip", () => ({
  getModelProviderInfo: (id: string) => ({ id, modelLabel: id, providerLabel: id }),
  ModelProviderChip: () => null,
}));

vi.mock("@/components/finetuning/finetuning-charts", () => ({
  ClassMetricsTable: () => null,
  ClassSeriesChart: () => null,
  ConfusionMatrixGrid: () => null,
  DirectionalMetricSeriesChart: () => null,
  MetricSeriesChart: () => null,
  MultiSeriesChart: ({ series }: { series: unknown }) => (
    <output aria-label="multi-series">{JSON.stringify(series)}</output>
  ),
}));

// Radix Tooltip needs its provider.
vi.mock("@/components/ui/tooltip", () => ({
  Tooltip: ({ children }: { children: ReactNode }) => <>{children}</>,
  TooltipContent: () => null,
  TooltipProvider: ({ children }: { children: ReactNode }) => <>{children}</>,
  TooltipTrigger: ({ children }: { children: ReactNode }) => <>{children}</>,
}));

import { TrainingMonitorPanel } from "./training-monitor";
import { TrainingSupervision } from "./training-supervision";

const job = {
  baseModel: "meta/llama-3.1-8b",
  capability: CAPABILITY_ID,
  createdAt: new Date("2026-01-01T00:00:00Z"),
  dataset: "ds-1",
  groupId: "grp-1",
  id: "job-a",
  name: "meta/llama-3.1-8b · Billing traces",
  progress: {
    judge_evals: [
      {
        aggregate_score: 0.8,
        created_at: "2026-01-01T00:00:00Z",
        id: "ev-1",
        kind: "final",
        model_id: SERVING_ID,
        status: "succeeded",
      },
    ],
  },
  status: "succeeded",
} as unknown as FinetuningJobList;

afterEach(() => {
  cleanup();
  mocks.detailJob = null;
  mocks.trainingAgent = { controls: [], reviews: [], unavailable: null };
  vi.unstubAllGlobals();
  vi.clearAllMocks();
  vi.mocked(apiClient.trainingExperiments.trainingExperimentsRetrieve).mockResolvedValue({
    evaluation: null,
    state: "training",
  } as TrainingExperiment);
  vi.mocked(apiClient.nativeEvaluations.nativeEvaluationsRetrieve).mockResolvedValue(null!);
});

it("shows the training agent without a header chip or supervision toggle", () => {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <TrainingSupervision jobId="job-a" status="running" terminal={false} />
    </QueryClientProvider>
  );
  expect(screen.getByText("Training agent")).toBeTruthy();
  expect(screen.queryByLabelText(/Learning health:/)).toBeNull();
  expect(screen.queryByRole("switch", { name: "Enable training supervision" })).toBeNull();
});

it("animates the training agent only while the run is active", () => {
  const client = new QueryClient();
  const panel = (status: string, terminal: boolean) => (
    <QueryClientProvider client={client}>
      <TrainingSupervision jobId="job-a" status={status} terminal={terminal} />
    </QueryClientProvider>
  );
  const { rerender } = renderComponent(panel("awaiting_launch", false));
  const eye = screen
    .getByLabelText("Training supervision")
    .querySelector("[data-slot='thinking-state-eye']");
  expect(eye?.getAttribute("src")).toBe("/favicon.png");

  rerender(panel("preparing", false));
  expect(eye?.getAttribute("src")).toContain("thinking-eye.gif");
  rerender(panel("running", false));
  expect(eye?.getAttribute("src")).toContain("thinking-eye.gif");
  rerender(panel("deploying", false));
  expect(eye?.getAttribute("src")).toBe("/favicon.png");
  rerender(panel("succeeded", true));
  expect(eye?.getAttribute("src")).toBe("/favicon.png");
  expect(screen.queryByText("Preparing")).toBeNull();
});

it("shows the training agent's recorded review beside the run metrics", async () => {
  mocks.trainingAgent = {
    controls: [],
    reviews: [
      {
        completedAt: new Date("2026-01-01T00:02:00Z"),
        createdAt: new Date("2026-01-01T00:01:00Z"),
        decision: "continue",
        id: "review-1",
        reason: "scheduled",
        state: "completed",
        step: 20,
        summary: "Validation loss improved at step 20.",
      },
    ],
    unavailable: null,
  };
  render(
    <QueryClientProvider client={new QueryClient()}>
      <TrainingMonitorPanel
        focusJobId="job-a"
        groupJobs={[job]}
        onFocusJob={vi.fn()}
        projectId={PROJECT_ID}
      />
    </QueryClientProvider>
  );

  const supervision = screen.getByLabelText("Training supervision");
  const toggle = within(supervision).getByRole("button", { name: "Training agent" });
  expect(toggle.getAttribute("aria-expanded")).toBe("false");
  fireEvent.click(toggle);
  expect(await within(supervision).findByText("Review training at step 20")).toBeTruthy();
  expect(toggle.getAttribute("aria-expanded")).toBe("true");
});

it("replays preparation inside the actual run card without live job actions", () => {
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe() {}
      unobserve() {}
      disconnect() {}
    }
  );
  mocks.detailJob = {
    ...job,
    events: [
      {
        createdAt: new Date("2026-01-01T10:00:00Z"),
        data: { status: "preparing" },
        eventType: "status_change",
        id: "prepare",
        message: "Preparing dataset",
      },
      {
        createdAt: new Date("2026-01-01T10:02:00Z"),
        data: { percent: 25, step: 10, train_loss: 1.2345 },
        eventType: "progress",
        id: "progress",
        message: "step 10",
      },
    ],
    progress: { activity: [] },
  };
  render(
    <QueryClientProvider client={new QueryClient()}>
      <TrainingMonitorPanel
        focusJobId="job-a"
        groupJobs={[job]}
        onFocusJob={vi.fn()}
        projectId={PROJECT_ID}
        replay
      />
    </QueryClientProvider>
  );
  expect(
    screen
      .getByRole("progressbar", { name: "Training setup stages" })
      .getAttribute("aria-valuetext")
  ).toBe("Stage 1 of 10");
  expect(screen.getByText("1/10")).toBeTruthy();
  expect(screen.getByText("Loss")).toBeTruthy();
  expect(screen.getByRole("log").textContent).toContain("Preparing dataset");
  expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  expect(screen.queryByRole("button", { name: "Cancel" })).toBeNull();
});

it("uses the same segmented progress track during training", () => {
  const training = {
    ...job,
    progress: { total_steps: 10, trained_steps: 5 },
    status: "running",
  } as unknown as FinetuningJobList;
  render(
    <QueryClientProvider client={new QueryClient()}>
      <TrainingMonitorPanel
        focusJobId="job-a"
        groupJobs={[training]}
        onFocusJob={vi.fn()}
        projectId={PROJECT_ID}
      />
    </QueryClientProvider>
  );
  const bar = screen.getByRole("progressbar", { name: "Training progress" });
  expect(bar.getAttribute("aria-valuenow")).toBe("50");
  expect(bar.children.length).toBeGreaterThan(10);
  expect([...bar.children].filter((block) => block.classList.contains("bg-primary"))).toHaveLength(
    bar.children.length / 2
  );
});

describe("TrainingMonitorPanel deployed-model lookup", () => {
  it("resolves the run's deployed model from outside a default project page", () => {
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={queryClient}>
        <TrainingMonitorPanel
          focusJobId="job-a"
          groupJobs={[job]}
          onFocusJob={vi.fn()}
          projectId={PROJECT_ID}
        />
      </QueryClientProvider>
    );

    expect(screen.getByTestId("row").getAttribute("data-deployed-uuid")).toBe("dm-target");
    expect(mocks.deployedParams).toHaveBeenCalledWith({
      capability: CAPABILITY_ID,
      pageSize: 100,
      projectId: PROJECT_ID,
    });
  });
});

it.each([
  "decision_cross_entropy",
  "decision_supervised",
])("shows native %s validation progress without chat token accuracy", (objective) => {
  const nativeJobs = ["Pilot", "Full corpus"].map((name, i) => ({
    ...job,
    id: `native-${i}`,
    name,
    progress: {
      diagnostics: {
        completed: 600,
        heartbeat_at: Date.now() / 1000,
        stage: "initial_validation",
        total: 1200,
        unit: "decisions",
      },
      eval_history: [
        {
          brier: 0.4,
          decisions: 1200,
          eval_loss: 1.2,
          hard_label_accuracy: 0.65,
          hard_label_decisions: 1000,
          step: 0,
        },
      ],
      phase: "training",
    },
    status: "running",
    trainingContract: { objective },
  })) as unknown as FinetuningJobList[];
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={queryClient}>
      <TrainingMonitorPanel
        focusJobId={null}
        groupJobs={nativeJobs}
        onFocusJob={vi.fn()}
        projectId={PROJECT_ID}
      />
    </QueryClientProvider>
  );
  expect(screen.getAllByText("Full corpus").length).toBeGreaterThan(0);
  expect(screen.getAllByText("9/10")).toHaveLength(2);
  expect(
    screen
      .getAllByRole("progressbar", { name: "Training setup stages" })
      .every((bar) => bar.getAttribute("aria-valuenow") === "8.5")
  ).toBe(true);
  expect(screen.getAllByText("Validating base model")).toHaveLength(2);
  expect(screen.queryByText("Token accuracy")).toBeNull();
});

it("overlays development loss across all experiments", async () => {
  mocks.monitoring.mockImplementation(({ id }: { id: string }) =>
    Promise.resolve({
      checks: [
        {
          metrics: { eval_loss: id === "native-0" ? 0.7 : 0.6 },
          state: "completed",
          step: 188,
          stream: "development",
        },
      ],
      nextOffset: null,
    })
  );
  const nativeJobs = ["Pilot", "Full corpus"].map((name, i) => ({
    ...job,
    id: `native-${i}`,
    name,
    progress: { phase: "training" },
    status: "running",
    trainingContract: { objective: "decision_cross_entropy" },
  })) as unknown as FinetuningJobList[];
  render(
    <QueryClientProvider
      client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
    >
      <TrainingMonitorPanel
        focusJobId={null}
        groupJobs={nativeJobs}
        onFocusJob={vi.fn()}
        projectId={PROJECT_ID}
      />
    </QueryClientProvider>
  );
  expect(await screen.findByText("Development loss")).toBeTruthy();
  expect((await screen.findAllByText(/0.7/)).length).toBeGreaterThan(0);
  expect(screen.getAllByText(/0.6/).length).toBeGreaterThan(0);
});

it("shows the frozen native plan beside its training job", () => {
  const native = {
    ...job,
    nativeEvaluation: {
      calibration: {},
      calls: {},
      config: {
        baseline: "base",
        participants: [
          { key: "base", kind: "foundation", model: job.baseModel, name: "Unchanged base" },
          {
            job: job.id,
            key: "candidate",
            kind: "trained",
            model: job.baseModel,
            name: "Trained model",
          },
        ],
        suites: { calibration: { cell: "cal", rows: 12 }, final: { cell: "final", rows: 48 } },
      },
      error: "",
      id: "native-plan",
      results: {},
      state: "waiting_for_checkpoint",
    },
    trainingContract: { objective: "decision_cross_entropy" },
  } as unknown as FinetuningJobList;
  render(
    <QueryClientProvider client={new QueryClient()}>
      <TrainingMonitorPanel
        focusJobId={native.id}
        groupJobs={[native]}
        onFocusJob={vi.fn()}
        projectId={PROJECT_ID}
      />
    </QueryClientProvider>
  );
  expect(screen.getAllByText("Waiting for checkpoint")).toHaveLength(2);
  expect(screen.getByText(/48 decisions/)).toBeTruthy();
  expect(screen.queryByText(/No eval dataset or eval set linked/)).toBeNull();
});

it.each([
  404, 403, 500,
])("treats only a missing optional training experiment as empty (HTTP %s)", async (status) => {
  const message =
    status === 404 ? "No TrainingExperiment matches the given query." : "Could not load experiment";
  vi.mocked(apiClient.trainingExperiments.trainingExperimentsRetrieve).mockRejectedValue(
    new ApiError(status, message, true)
  );
  const native = {
    ...job,
    nativeEvaluation: null,
    trainingContract: { objective: "decision_cross_entropy" },
  } as FinetuningJobList;
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <TrainingMonitorPanel
        focusJobId={native.id}
        groupJobs={[native]}
        onFocusJob={vi.fn()}
        projectId={PROJECT_ID}
      />
    </QueryClientProvider>
  );
  if (status === 404) {
    expect(await screen.findByText("No final evaluation recorded")).toBeTruthy();
    expect(screen.queryByText(message)).toBeNull();
    expect(client.getQueryData(["training-experiment", PROJECT_ID, native.groupId])).toBeNull();
  } else {
    expect(await screen.findByText(message)).toBeTruthy();
    expect(screen.queryByText("No final evaluation recorded")).toBeNull();
  }
  expect(apiClient.nativeEvaluations.nativeEvaluationsRetrieve).not.toHaveBeenCalled();
});

it.each([
  1, 3,
])("loads the run-pinned benchmark for an experiment with %s training jobs", async (count) => {
  const nativeJobs = Array.from({ length: count }, (_, index) => ({
    ...job,
    id: `native-job-${index}`,
    nativeEvaluation: null,
    trainingContract: { objective: "decision_cross_entropy" },
  })) as FinetuningJobList[];
  const evaluation = {
    calls: {},
    config: {
      participants: nativeJobs.map((j, i) => ({
        job: j.id,
        key: `candidate-${i}`,
        kind: "trained",
        model: j.baseModel,
        name: j.name,
      })),
    },
    id: "run-pinned-plan",
    name: "Frozen run benchmark",
    results: {},
    state: "draft",
  } as NativeEvaluation;
  vi.mocked(apiClient.trainingExperiments.trainingExperimentsRetrieve).mockResolvedValue({
    evaluation: evaluation.id,
    state: "training",
  } as TrainingExperiment);
  vi.mocked(apiClient.nativeEvaluations.nativeEvaluationsRetrieve).mockResolvedValue(evaluation);
  render(
    <QueryClientProvider
      client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
    >
      <TrainingMonitorPanel
        focusJobId={null}
        groupJobs={nativeJobs}
        onFocusJob={vi.fn()}
        projectId={PROJECT_ID}
      />
    </QueryClientProvider>
  );
  expect(screen.queryByText("No final evaluation recorded")).toBeNull();
  const table = await screen.findByRole("table", { name: "Evaluation jobs" });
  expect(within(table).getAllByRole("row")).toHaveLength(count + 1);
  expect(screen.getAllByRole("link", { name: "Frozen run benchmark" })).toHaveLength(count);
  expect(apiClient.nativeEvaluations.nativeEvaluationsRetrieve).toHaveBeenCalledWith({
    id: "run-pinned-plan",
  });
});

it.each([
  { range: [913, 2184], remaining: "15–37 min training remaining (estimate)" },
  { range: null, remaining: null },
  { range: [-1, 2184], remaining: null },
  { range: [2184, 913], remaining: null },
])("shows elapsed time and only a valid range in minutes: $range", ({ range, remaining }) => {
  const running = {
    ...job,
    progress: { elapsed_seconds: 728, eta_range_seconds: range, eta_seconds: 60 },
    status: "running",
  } as unknown as FinetuningJobList;
  render(
    <QueryClientProvider client={new QueryClient()}>
      <TrainingMonitorPanel
        focusJobId={null}
        groupJobs={[running]}
        onFocusJob={vi.fn()}
        projectId={PROJECT_ID}
      />
    </QueryClientProvider>
  );
  const label = screen.getByText(/elapsed/).textContent;
  expect(label).toContain("12m 08s elapsed");
  if (remaining) expect(label).toContain(remaining);
  else expect(label).not.toContain("remaining");
  expect(label).not.toContain("~1m");
});

it("keeps elapsed time moving from the recorded start when provider progress stops", () => {
  const running = {
    ...job,
    startedAt: new Date(Date.now() - 5 * 60_000),
    status: "running",
  } as FinetuningJobList;
  const snapshot = buildExperimentSnapshot(
    running,
    { progress: { elapsed_seconds: 88 } } as LossCurveData,
    "var(--chart-1)"
  );
  expect(snapshot.progress.elapsed_seconds).toBeGreaterThanOrEqual(300);
});

it("describes local submission recovery without claiming a provider stage is missing", () => {
  const unresolved = {
    ...job,
    progress: {},
    status: "submission_unknown",
  } as unknown as FinetuningJobList;
  render(
    <QueryClientProvider client={new QueryClient()}>
      <TrainingMonitorPanel
        focusJobId={null}
        groupJobs={[unresolved]}
        onFocusJob={vi.fn()}
        projectId={PROJECT_ID}
      />
    </QueryClientProvider>
  );
  expect(screen.getAllByText("Reconciling training submission")).toHaveLength(2);
  expect(screen.queryByText(/provider stage not reported/)).toBeNull();
});

it("shows model loading in the setup indicator and exposes the saved stage history", () => {
  const loading = {
    ...job,
    progress: {
      activity: [
        { message: "Checking base model weights", ts: 1 },
        { message: "Loading base model onto GPU", ts: 2 },
      ],
      diagnostics: {
        heartbeat_at: Date.now() / 1000 - 5,
        last_progress_at: Date.now() / 1000 - 120,
        stage: "loading_model",
        stage_started_at: Date.now() / 1000 - 120,
      },
      phase: "training",
      stage: "loading_model",
    },
    status: "running",
  } as unknown as FinetuningJobList;
  render(
    <QueryClientProvider client={new QueryClient()}>
      <TrainingMonitorPanel
        focusJobId={null}
        groupJobs={[loading]}
        onFocusJob={vi.fn()}
        projectId={PROJECT_ID}
      />
    </QueryClientProvider>
  );
  expect(screen.getByText("Loading model")).toBeTruthy();
  expect(
    within(screen.getByRole("group", { name: "Training setup stage" })).getByText("6/10")
  ).toBeTruthy();
  expect(screen.getByRole("progressbar", { name: "Training setup stages" })).toBeTruthy();
  expect(screen.queryByText(/worker heartbeat|loading percentage|in this stage/i)).toBeNull();
  expect(screen.queryByRole("progressbar", { name: "Training progress" })).toBeNull();
  expect(screen.getAllByRole("button", { name: "Show activity log" }).length).toBeGreaterThan(0);
});

it("shows the actual startup substage without a heartbeat readout", () => {
  const loading = {
    ...job,
    progress: {
      diagnostics: { stage: "configuring_adapters" },
      stage: "configuring_adapters",
    },
    status: "running",
  } as unknown as FinetuningJobList;
  render(
    <QueryClientProvider client={new QueryClient()}>
      <TrainingMonitorPanel
        focusJobId={null}
        groupJobs={[loading]}
        onFocusJob={vi.fn()}
        projectId={PROJECT_ID}
      />
    </QueryClientProvider>
  );
  expect(screen.getByText("Configuring adapters")).toBeTruthy();
  expect(screen.getByText("7/10")).toBeTruthy();
  expect(screen.queryByText(/heartbeat/i)).toBeNull();
  expect(screen.queryByText(/Base weights ready/)).toBeNull();
});

it("does not present the last running step as the outcome of a cancelled job", () => {
  const cancelled = {
    ...job,
    progress: {
      activity: [{ kind: "stage", message: "Training started", ts: 1 }],
      phase: "training",
      stage: "training",
    },
    status: "cancelled",
  } as unknown as FinetuningJobList;
  render(
    <QueryClientProvider client={new QueryClient()}>
      <TrainingMonitorPanel
        focusJobId={null}
        groupJobs={[cancelled]}
        onFocusJob={vi.fn()}
        projectId={PROJECT_ID}
      />
    </QueryClientProvider>
  );
  expect(screen.getByText("Cancelled")).toBeTruthy();
  expect(screen.queryByText("Training started")).toBeNull();
});

it("keeps row-level preparation progress when the live metrics response has no preparation field", () => {
  const preparing = {
    ...job,
    progress: {
      preparation: { completed_rows: 250, state: "running", total_rows: 1000 },
    },
    status: "preparing",
  } as unknown as FinetuningJobList;
  const curves = { progress: { diagnostics: {} } } as LossCurveData;
  const snapshot = buildExperimentSnapshot(preparing, curves, "var(--chart-1)");
  expect(stageStatusLine(snapshot.liveProgress)).toContain("250 / 1,000 rows");
});

it("shows measured setup counts in the run and its activity log", () => {
  const preparing = {
    ...job,
    progress: {
      activity: [
        {
          kind: "progress",
          message: "Tokenizing · 250 / 1,000 rows · 2 shards committed · 20 rows reused",
        },
      ],
      preparation: {
        completed_rows: 250,
        stage: "tokenizing",
        state: "running",
        total_rows: 1000,
      },
    },
    status: "preparing",
  } as unknown as FinetuningJobList;
  render(
    <QueryClientProvider client={new QueryClient()}>
      <TrainingMonitorPanel
        focusJobId="job-a"
        groupJobs={[preparing]}
        onFocusJob={vi.fn()}
        projectId={PROJECT_ID}
      />
    </QueryClientProvider>
  );
  expect(screen.getByText("Tokenizing")).toBeTruthy();
  expect(screen.getByText("250 / 1,000 rows")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Show activity log" }));
  const terminal = screen.getByRole("log");
  expect(terminal.textContent).toContain("2 shards committed · 20 rows reused");
  expect(terminal.textContent?.match(/Tokenizing · 250 \/ 1,000 rows/g)).toHaveLength(1);
});

it("shows measured preparation completion without treating an upload as finished tokenization", () => {
  expect(
    stageStatusLine({
      preparation: { completed_rows: 250, stage: "tokenizing", state: "running", total_rows: 1000 },
    })
  ).toBe("Tokenizing · 250 / 1,000 rows (25%)");
  expect(
    stageStatusLine({
      preparation: {
        completed_rows: 1000,
        stage: "uploading",
        state: "starting",
        total_rows: 1000,
      },
    })
  ).toBe("Uploading training data · 1,000 rows prepared");
  expect(stageLabel({ stage: "loading_model" })).toBe("Loading model");
  expect(stageDetailLine({ stage: "loading_model" })).toBe(
    "Base weights ready · loading onto training GPU"
  );
});

it("tracks recorded setup stages and measured work within a stage", () => {
  expect(trainingSetupStage({ stage: "checking_training_configuration" }, "preparing")).toEqual({
    current: 1,
    fraction: null,
    total: 10,
  });
  expect(
    trainingSetupStage(
      { diagnostics: { stage: "uploading_selections" }, stage: "transferring" },
      "preparing"
    )
  ).toEqual({ current: 3, fraction: null, total: 10 });
  expect(trainingSetupStage({ stage: "loading_model" }, "running")).toEqual({
    current: 6,
    fraction: null,
    total: 10,
  });
  expect(trainingSetupStage({ stage: "starting_optimizer" }, "running")).toEqual({
    current: 10,
    fraction: null,
    total: 10,
  });
  expect(
    trainingSetupStage(
      { preparation: { completed_rows: 250, state: "running", total_rows: 1000 } },
      "preparing"
    )?.fraction
  ).toBe(0.25);
  expect(
    trainingSetupStage(
      { diagnostics: { completed: 5, stage: "building_training_dataset", total: 10 } },
      "running"
    )?.fraction
  ).toBe(0.5);
  expect(
    trainingSetupStage(
      {
        diagnostics: {
          files_completed: 1,
          files_total: 2,
          measurement: "provider_acknowledged_files",
          stage: "uploading_selections",
        },
      },
      "preparing"
    )?.fraction
  ).toBe(0.5);
  expect(
    trainingSetupStage({ download: { pct: 35 }, stage: "downloading_base_model" }, "running")
      ?.fraction
  ).toBe(0.35);
  expect(trainingSetupStage({ trained_steps: 1 }, "running")).toBeNull();
  expect(trainingSetupStage(null, "queued")).toBeNull();
  expect(
    trainingSetupMeasurement({
      diagnostics: {
        completed: 1024,
        files_completed: 1,
        files_total: 2,
        measurement: "provider_acknowledged_files",
        stage: "uploading_selections",
        total: 2048,
        unit: "bytes",
      },
    })?.text
  ).toBe("1 / 2 files");
  expect(
    trainingSetupMeasurement({
      download: { downloaded_gb: 2, total_gb: 8 },
      stage: "downloading_base_model",
    })?.text
  ).toBe("2.0 / 8.0 GB");
  expect(
    trainingSetupMeasurement({
      preparation: {
        completed_rows: 1000,
        stage: "uploading",
        state: "running",
        total_rows: 1000,
      },
    })
  ).toBeNull();
  expect(
    trainingSetupMeasurement({
      preparation: {
        completed_rows: 1000,
        files_completed: 0,
        files_total: 1,
        stage: "uploading",
        state: "starting",
        total_rows: 1000,
      },
    })?.text
  ).toBe("0 / 1 files");
});

it("identifies upload counts as acknowledged bytes rather than live network progress", () => {
  const progress = {
    diagnostics: {
      completed: 1024,
      files_completed: 1,
      files_total: 2,
      measurement: "provider_acknowledged_files",
      stage: "uploading_selections",
      total: 2048,
      unit: "bytes",
    },
    stage: "transferring",
  };
  expect(stageDetailLine(progress)).toContain("1 KiB / 2 KiB acknowledged");
  expect(stageDetailLine(progress)).toContain("1 / 2 files");
  expect(stageLabel(progress)).toBe("Transferring data");
});

it("shows live completed steps while the stored snapshot still reports setup", async () => {
  vi.mocked(apiClient.finetuningJobs.finetuningJobsLiveProgressRetrieveRaw).mockResolvedValue({
    raw: new Response('data: {"type":"step","attempt":"call","step":7,"total_steps":100}\n\n'),
  } as never);
  const running = {
    ...job,
    progress: { stage: "loading_model", trained_steps: null },
    status: "running",
  } as unknown as FinetuningJobList;
  render(
    <QueryClientProvider client={new QueryClient()}>
      <TrainingMonitorPanel
        focusJobId="job-a"
        groupJobs={[running]}
        onFocusJob={vi.fn()}
        projectId={PROJECT_ID}
      />
    </QueryClientProvider>
  );
  expect(await screen.findByText("Step 7 / 100")).toBeTruthy();
  expect(
    screen.getByRole("progressbar", { name: "Training progress" }).getAttribute("aria-valuenow")
  ).toBe("7");
});
