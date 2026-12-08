// @vitest-environment jsdom
// covers: live-console
import type { ReactNode } from "react";

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { Capability, DeployedModel, FinetuningJobList } from "@/openapi";

const CAPABILITY_ID = "00000000-0000-4000-8000-000000000010";
const PROJECT_ID = "00000000-0000-4000-8000-000000000001";
const JOB_ID = "job-a";

const mocks = vi.hoisted(() => ({
  capabilitiesPartialUpdate: vi.fn(),
  useCapabilityDetailQuery: vi.fn(),
  useDeployedModelQuery: vi.fn(),
  useDeployedModelsQuery: vi.fn(),
}));

vi.mock("@/hooks/use-query", () => ({ useCapabilityDetailQuery: mocks.useCapabilityDetailQuery }));
vi.mock("@/hooks/use-inference", () => ({
  useDeployedModelQuery: mocks.useDeployedModelQuery,
  useDeployedModelsQuery: mocks.useDeployedModelsQuery,
}));
vi.mock("@/client", () => ({
  default: { capabilities: { capabilitiesPartialUpdate: mocks.capabilitiesPartialUpdate } },
}));

// TooltipContent must render: a blocked control's reason is asserted from it.
vi.mock("@/components/ui/tooltip", () => ({
  Tooltip: ({ children }: { children: ReactNode }) => <>{children}</>,
  TooltipContent: ({ children }: { children: ReactNode }) => <div>{children}</div>,
  TooltipTrigger: ({ children }: { children: ReactNode }) => <>{children}</>,
}));

import { ModelLiveAction } from "./model-live-action";

const job = {
  capability: CAPABILITY_ID,
  id: JOB_ID,
  status: "succeeded",
} as unknown as FinetuningJobList;

const deployment = (id: string, maxModelLen = 4096): DeployedModel =>
  ({
    finetuningJobId: JOB_ID,
    id,
    maxModelLen,
    modelId: `ft:${id}`,
    status: "ready",
  }) as unknown as DeployedModel;

const capabilityState = (over: Partial<Capability> = {}): Capability =>
  ({
    activeModel: null,
    id: CAPABILITY_ID,
    name: "invoice-capability",
    ...over,
  }) as unknown as Capability;

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

const renderAction = ({
  capability,
  capabilityPending = !capability,
  deployedPending = false,
  models = [deployment("dm-1")],
  ...props
}: {
  capability: Capability | undefined;
  capabilityPending?: boolean;
  deployedPending?: boolean;
  models?: DeployedModel[];
  capabilityId?: string | null;
  model?: DeployedModel;
  promote?: boolean;
}) => {
  mocks.useCapabilityDetailQuery.mockReturnValue({
    data: capability,
    isPending: capabilityPending,
  });
  mocks.useDeployedModelsQuery.mockReturnValue({
    data: deployedPending ? undefined : { count: models.length, results: models },
    isPending: deployedPending,
  });
  mocks.useDeployedModelQuery.mockReturnValue({
    data: capability?.activeModel
      ? deployment(capability.activeModel, capability.activeModel === "dm-wide" ? 8192 : 4096)
      : undefined,
    isPending: false,
  });
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={queryClient}>
      <ModelLiveAction
        capabilityId={CAPABILITY_ID}
        jobs={[job]}
        projectId={PROJECT_ID}
        {...props}
      />
    </QueryClientProvider>
  );
};

const skeleton = () => document.querySelector("[data-slot='skeleton']");

describe("ModelLiveAction — the model action state", () => {
  it("offers model activation on both mounts", () => {
    renderAction({ capability: capabilityState() });
    expect(screen.getByRole("button", { name: "Make live — ft:dm-1" })).toBeTruthy();
    expect(screen.queryByText("Copy prompt")).toBeNull();

    cleanup();
    renderAction({ capability: capabilityState(), model: deployment("dm-1") });
    expect(screen.getByRole("button", { name: "Make live — ft:dm-1" })).toBeTruthy();
    expect(screen.queryByText("Copy prompt")).toBeNull();
  });

  it("has no activation action when the job has no capability", () => {
    renderAction({ capability: undefined, capabilityId: null });

    expect(screen.queryByRole("button", { name: /Make live/ })).toBeNull();
    expect(screen.queryByText("Copy prompt")).toBeNull();
  });

  it("waits on a skeleton while the capability loads", () => {
    renderAction({ capability: undefined });

    expect(skeleton()).not.toBeNull();
  });
});

describe("ModelLiveAction — the retarget state", () => {
  it("retargets from the run card", async () => {
    mocks.capabilitiesPartialUpdate.mockResolvedValue({});
    renderAction({
      capability: capabilityState({ activeModel: "dm-other" }),
    });

    fireEvent.click(screen.getByLabelText("Make live — ft:dm-1"));

    await waitFor(() =>
      expect(mocks.capabilitiesPartialUpdate).toHaveBeenCalledWith({
        id: CAPABILITY_ID,
        patchedCapabilityRequest: { activeModel: "dm-1" },
      })
    );
  });

  it("retargets the model the detail page hands it directly", async () => {
    mocks.capabilitiesPartialUpdate.mockResolvedValue({});
    renderAction({
      capability: capabilityState({ activeModel: "dm-other" }),
      // A model whose job is not in `jobs` at all: the page hands it over directly.
      model: { ...deployment("dm-page"), finetuningJobId: "job-z" } as DeployedModel,
    });

    fireEvent.click(screen.getByLabelText("Make live — ft:dm-page"));

    await waitFor(() =>
      expect(mocks.capabilitiesPartialUpdate).toHaveBeenCalledWith({
        id: CAPABILITY_ID,
        patchedCapabilityRequest: { activeModel: "dm-page" },
      })
    );
  });

  // Inherited from the Models tab through the shared mutation.
  it("asks before narrowing the context window", async () => {
    renderAction({
      capability: capabilityState({ activeModel: "dm-wide" }),
      models: [deployment("dm-1", 4096)],
    });

    fireEvent.click(screen.getByLabelText("Make live — ft:dm-1"));

    expect(
      await screen.findByText(/accepts 4,096 tokens of context, down from 8,192/)
    ).toBeTruthy();
    expect(mocks.capabilitiesPartialUpdate).not.toHaveBeenCalled();
  });

  // A real `disabled` cancels the element's own pointer events, so the tooltip
  // carrying the reason could never open.
  it("blocks a deployment that cannot serve the alias without silencing the reason", () => {
    renderAction({
      capability: capabilityState({ activeModel: "dm-other" }),
      model: { ...deployment("dm-1"), status: "deploying" } as DeployedModel,
    });

    const button = screen.getByLabelText("Make live — ft:dm-1");
    expect(button).toHaveProperty("disabled", false);
    expect(button.getAttribute("aria-disabled")).toBe("true");
    expect(
      screen.getByText("Still deploying — it can serve the alias once it is ready.")
    ).toBeTruthy();

    fireEvent.click(button);
    expect(mocks.capabilitiesPartialUpdate).not.toHaveBeenCalled();
  });
});

describe("ModelLiveAction — no candidate", () => {
  it("holds the control's place while the deployments load", () => {
    renderAction({
      capability: capabilityState({ activeModel: "dm-other" }),
      deployedPending: true,
    });

    expect(skeleton()).not.toBeNull();
    expect(screen.queryByText(/no longer available/)).toBeNull();
  });

  it("says the run's deployment is gone once the query has settled without it", () => {
    renderAction({
      capability: capabilityState({ activeModel: "dm-other" }),
      models: [],
    });

    expect(skeleton()).toBeNull();
    const button = screen.getByRole("button", { name: /Make live/ });
    expect(button.getAttribute("aria-disabled")).toBe("true");
    expect(screen.getByText(/no longer available/)).toBeTruthy();
  });
});

describe("ModelLiveAction — the live state", () => {
  // A permanently disabled button composited under the contrast floor, and
  // `check:contrast` cannot see an opacity utility.
  it("states the live model as a badge rather than a disabled button", () => {
    renderAction({ capability: capabilityState({ activeModel: "dm-1" }) });

    const badge = screen.getByText("Live model");
    expect(badge.getAttribute("data-slot")).toBe("badge");
    // Keyboard-reachable, so its tooltip is too.
    expect(badge.getAttribute("tabindex")).toBe("0");
    expect(document.querySelector("[disabled]")).toBeNull();
  });
});

describe("ModelLiveAction — activation progress", () => {
  it("restores server progress without marking the candidate live", () => {
    renderAction({
      capability: capabilityState({
        activation: { stage: "verifying", target: "dm-1" } as Capability["activation"],
        activeModel: "dm-old",
      }),
    });
    expect(screen.getByLabelText("Model activation")).toBeTruthy();
    expect(screen.getByText("Stage 2/3: Wake & verify")).toBeTruthy();
    expect(screen.queryByText("Live model")).toBeNull();
    fireEvent.click(screen.getByLabelText("Make live — ft:dm-1"));
    expect(mocks.capabilitiesPartialUpdate).not.toHaveBeenCalled();
  });

  it("shows the failed stage and retries the same model", async () => {
    mocks.capabilitiesPartialUpdate.mockResolvedValue({});
    renderAction({
      capability: capabilityState({
        activation: {
          error: "GPU ran out of memory.",
          failedStage: "verifying",
          stage: "failed",
          target: "dm-1",
        } as Capability["activation"],
      }),
    });
    expect(screen.getByText("Stage 2/3: Wake & verify · Failed")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Retry activation" }));
    await waitFor(() =>
      expect(mocks.capabilitiesPartialUpdate).toHaveBeenCalledWith({
        id: CAPABILITY_ID,
        patchedCapabilityRequest: { activeModel: "dm-1" },
      })
    );
  });

  it("distinguishes live routing from application traffic", () => {
    renderAction({ capability: capabilityState({ activeModel: "dm-1" }) });
    expect(screen.getByText("Live model")).toBeTruthy();
    expect(screen.getByText("Waiting for first application request")).toBeTruthy();
  });
});
