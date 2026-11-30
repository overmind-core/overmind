// @vitest-environment jsdom
// covers: live-console
// Forwarding `?capability=all` would 400 the list (the backend filter is a
// `UUIDFilter`), and re-filtering a fetched page client-side would leave `count`
// describing a different set than `results`.
// `-` prefix: not a route, per `routeFileIgnorePrefix`.
import type { ReactNode } from "react";

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

// `Route` is the same object the component reads its search + navigate off.
const routeState = vi.hoisted(() => ({
  navigate: vi.fn(),
  search: {} as Record<string, unknown>,
}));

vi.mock("@tanstack/react-router", () => ({
  createFileRoute: () => (options: { component: () => ReactNode }) => ({
    options,
    useNavigate: () => routeState.navigate,
    useSearch: () => routeState.search,
  }),
  Link: ({ children }: { children?: ReactNode }) => <a href="/model">{children}</a>,
  useNavigate: () => routeState.navigate,
}));

const deployedModelsQuery = vi.hoisted(() => vi.fn());
const inference = vi.hoisted(() => ({
  activityPending: false,
  capabilitiesLoading: false,
  dedicated: null as Record<string, unknown> | null,
  metrics: undefined as Record<string, unknown> | undefined,
  models: [] as Record<string, unknown>[],
}));
vi.mock("@/hooks/use-inference", () => ({
  useDedicatedDeploymentQuery: () => ({ data: inference.dedicated, isLoading: false }),
  useDedicatedGpusQuery: () => ({ data: undefined }),
  useDeployedModelsQuery: (params: unknown) => {
    deployedModelsQuery(params);
    return {
      data: { count: inference.models.length, results: inference.models },
      isLoading: false,
    };
  },
  useModelActivityQuery: () => ({ data: undefined, isPending: inference.activityPending }),
  useModelLiveQuery: () => ({ data: undefined }),
  useModelMetricsQuery: () => ({ data: inference.metrics }),
  useStartDedicatedMutation: () => ({ isPending: false, mutate: () => {} }),
  useStopDedicatedMutation: () => ({ isPending: false, mutate: () => {} }),
  useUpdateDedicatedMutation: () => ({ isPending: false, mutate: () => {} }),
}));

vi.mock("@/hooks/use-evaluations", () => ({
  useProjectCapabilitiesQuery: () => ({
    data: { results: [{ id: "capability-1", name: "billing-bot" }] },
    isLoading: inference.capabilitiesLoading,
  }),
}));

// Same mock, same reason, as `-inference.search.test.ts`.
vi.mock("@/components/model-provider-chip", () => ({
  getModelProviderInfo: (id: string) => ({ id, modelLabel: id, providerLabel: id }),
  ModelProviderChip: () => null,
}));

import { Route } from "./inference";

const InferencePage = (Route as unknown as { options: { component: () => ReactNode } }).options
  .component;

// `useDebouncedValue` is deliberately NOT mocked: the mount guard below holds
// only because the real hook seeds with the incoming value.
const renderPage = (search: Record<string, unknown>) => {
  routeState.search = {
    inf_capability: "all",
    inf_search: "",
    page: 1,
    page_size: 25,
    projectId: "proj-1",
    ...search,
  };
  return render(
    <QueryClientProvider client={new QueryClient()}>
      <InferencePage />
    </QueryClientProvider>
  );
};

const lastQueryParams = () => deployedModelsQuery.mock.calls.at(-1)?.[0];

const searchBox = () => screen.getByLabelText<HTMLInputElement>("Search models");
const type = (value: string) => act(() => fireEvent.change(searchBox(), { target: { value } }));

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  routeState.navigate.mockClear();
  deployedModelsQuery.mockClear();
  inference.activityPending = false;
  inference.capabilitiesLoading = false;
  inference.metrics = undefined;
  inference.dedicated = null;
  inference.models = [];
});

describe("Inference capability filter request scope", () => {
  it("sends no capability param while the list is unfiltered", () => {
    renderPage({});

    expect(lastQueryParams()).toMatchObject({ capability: undefined, projectId: "proj-1" });
  });

  it("scopes the request to the selected capability", () => {
    renderPage({ inf_capability: "capability-1" });

    expect(lastQueryParams()).toMatchObject({ capability: "capability-1" });
  });

  // `DeployedModelFilter.capability` matches this sentinel against a null join rather
  // than parsing it as a UUID, so stripping it would silently unfilter the list.
  it("forwards the no-capability sentinel rather than stripping it", () => {
    renderPage({ inf_capability: "__none__" });

    expect(lastQueryParams()).toMatchObject({ capability: "__none__" });
  });
});

// `?search=` runs against the viewset's `search_fields` (`model_id`,
// `base_model_id`, `finetuning_job__name`); a client-side pass would leave a
// match on page 2 unfindable.
describe("Inference search request scope", () => {
  it("forwards the committed search term", () => {
    renderPage({ inf_search: "llama" });

    expect(lastQueryParams()).toMatchObject({ search: "llama" });
  });

  it("keeps the request on the committed term while a draft is in flight", () => {
    vi.useFakeTimers();
    renderPage({ inf_search: "llama" });

    type("llama-3-8b");

    expect(lastQueryParams()).toMatchObject({ search: "llama" });
    expect(routeState.navigate).not.toHaveBeenCalled();
  });

  // 400ms, matching the training, evaluations, optimiser and datasets lists.
  it("publishes the settled term to the url, back on page 1", () => {
    vi.useFakeTimers();
    renderPage({ page: 3 });

    type("llama");
    expect(routeState.navigate).not.toHaveBeenCalled();
    act(() => vi.advanceTimersByTime(400));

    const { search } = routeState.navigate.mock.calls[0][0];
    expect(search({ inf_search: "", page: 3 })).toEqual({ inf_search: "llama", page: 1 });
  });

  // The debounce seeds with the incoming value, so an unguarded effect would
  // fire on mount and reset a deep-linked page to 1.
  it("leaves a deep-linked page alone on mount", () => {
    vi.useFakeTimers();
    renderPage({ inf_search: "llama", page: 3 });

    act(() => vi.advanceTimersByTime(400));

    expect(routeState.navigate).not.toHaveBeenCalled();
  });

  // Waiting 400ms to unfilter reads as a dropped click.
  it("commits the field's own clear immediately", () => {
    vi.useFakeTimers();
    renderPage({ inf_search: "llama", page: 3 });

    fireEvent.click(screen.getByRole("button", { name: "Clear search" }));

    const { search } = routeState.navigate.mock.calls[0][0];
    expect(search({ inf_search: "llama", page: 3 })).toEqual({ inf_search: "", page: 1 });
  });
});

describe("Inference search card filtering", () => {
  // Without the flag a narrowed list falls to the "No deployed models" state,
  // which reads as data loss and offers no way back out.
  it.each([
    ["nothing", {}, false],
    ["a capability", { inf_capability: "capability-1" }, true],
    ["a committed search", { inf_search: "nope" }, true],
    ["a deployment type", { inf_deployment: "dedicated" }, true],
  ])("narrowed by %s: %o reads as filtered=%s", (_label, search, filtered) => {
    renderPage(search);

    expect(screen.queryByText("No matching models") !== null).toBe(filtered);
  });

  it("counts an uncommitted draft, unless it is only whitespace", () => {
    vi.useFakeTimers();
    renderPage({});

    type("   ");
    expect(screen.queryByText("No matching models")).toBeNull();

    type("ll");
    expect(screen.getByText("No matching models")).toBeTruthy();
  });

  it("clears a search and a capability filter together", () => {
    vi.useFakeTimers();
    renderPage({ inf_capability: "capability-1", inf_search: "llama", page: 3 });

    expect(screen.getByText("No matching models")).toBeTruthy();
    fireEvent.click(screen.getAllByRole("button", { name: "Clear filters" })[0]);

    const { search } = routeState.navigate.mock.calls[0][0];
    expect(search({ inf_capability: "capability-1", inf_search: "llama", page: 3 })).toEqual({
      inf_capability: "all",
      inf_deployment: "all",
      inf_search: "",
      page: 1,
    });
    // A stale draft would keep Clear on screen over an unfiltered list.
    expect(searchBox().value).toBe("");
  });

  it("keeps both filters on the request at once", () => {
    renderPage({ inf_capability: "capability-1", inf_search: "llama" });

    expect(lastQueryParams()).toMatchObject({ capability: "capability-1", search: "llama" });
  });
});

it("sends deployment type and metric ordering to the paginated query", () => {
  renderPage({ inf_deployment: "dedicated", inf_ordering: "-recent_requests", page: 3 });
  expect(lastQueryParams()).toMatchObject({
    deploymentType: "dedicated",
    ordering: "-recent_requests",
    page: 3,
  });
});

describe("Inference model card", () => {
  const model = { baseModelId: "base", id: "model-1", modelId: "ft-model", status: "ready" };

  it("keeps a deleted model out of navigation and API snippets", () => {
    inference.models = [{ ...model, status: "deleted" }];
    renderPage({});

    expect(screen.queryByRole("link")).toBeNull();
    expect(
      screen.getByRole<HTMLButtonElement>("button", { name: "Serverless API snippet" }).disabled
    ).toBe(true);
  });

  it("shows a ready model's serving state beside a stopped dedicated deployment", () => {
    inference.models = [model];
    inference.dedicated = { gpuType: "L4", modelId: "dedicated/ft-model", status: "offline" };
    renderPage({});

    const card = screen.getByLabelText("ft-model");
    expect(card.textContent).toContain("Offline");
    expect(card.textContent).toContain("Unknown");
  });

  it("holds the first layout until the capability controls are ready", () => {
    inference.capabilitiesLoading = true;
    inference.models = [model];
    renderPage({});

    expect(screen.getByText("Loading models")).toBeTruthy();
    expect(screen.queryByLabelText("Search models")).toBeNull();
    expect(screen.queryByLabelText("ft-model")).toBeNull();
  });

  it("keeps summary metrics and trends together while the trend request is pending", () => {
    inference.models = [model];
    inference.metrics = { failedRequestCount: 0, requestCount: 123 };
    inference.activityPending = true;
    renderPage({});

    const traffic = screen.getByLabelText("Application traffic · last 24 hours");
    expect(traffic.getAttribute("aria-busy")).toBe("true");
    expect(traffic.textContent).not.toContain("123");
    expect(traffic.textContent).not.toContain("No measurements");
  });
});
