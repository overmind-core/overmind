// @vitest-environment jsdom
// covers: console-logic
import { QueryClient } from "@tanstack/react-query";
import {
  createMemoryHistory,
  createRootRoute,
  createRoute,
  createRouter,
  RouterProvider,
} from "@tanstack/react-router";
import { act, cleanup, render } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import { datasetsSearchSchema, trainingSearchSchema } from "@/lib/schemas";
import {
  clearStaleWorkspaceTab,
  retainWorkspaceTab,
  workspaceTabDestination,
} from "@/lib/workspace-navigation";

const root = createRootRoute();
const auth = createRoute({
  beforeLoad: ({ location }) => clearStaleWorkspaceTab(location),
  getParentRoute: () => root,
  id: "/_auth",
});
const home = createRoute({ component: () => null, getParentRoute: () => auth, path: "/" });
const training = createRoute({
  component: () => null,
  getParentRoute: () => auth,
  path: "/training",
  search: { middlewares: [retainWorkspaceTab("/training")] },
  validateSearch: trainingSearchSchema,
});
const datasets = createRoute({
  component: () => null,
  getParentRoute: () => auth,
  path: "/datasets",
  search: { middlewares: [retainWorkspaceTab("/datasets")] },
  validateSearch: datasetsSearchSchema,
});
const experiment = createRoute({
  component: () => null,
  getParentRoute: () => auth,
  path: "/experiments/$experimentId",
});
const routeTree = root.addChildren([auth.addChildren([home, training, datasets, experiment])]);

function mount(initial: string) {
  const history = createMemoryHistory({ initialEntries: [initial] });
  const router = createRouter({
    context: {
      auth: { isLoaded: true, isSignedIn: true },
      queryClient: new QueryClient(),
    },
    history,
    routeTree,
  });
  render(<RouterProvider router={router} />);
  return router;
}

async function follow(router: ReturnType<typeof mount>, href: string) {
  let loads = 0;
  const unsubscribe = router.subscribe("onBeforeLoad", () => {
    if (++loads > 8) throw new Error(`workspace tab navigation did not settle at ${href}`);
  });
  try {
    await act(async () => {
      await router.navigate(workspaceTabDestination(href));
    });
    return router.state.location;
  } finally {
    unsubscribe();
  }
}

afterEach(() => {
  cleanup();
});

describe("workspace tab switches", () => {
  it("opens the selected tab instead of reapplying another section's tab id", async () => {
    const router = mount("/training?projectId=p&workspaceTab=%2Ftraining%3Aone");
    await router.load();
    const homeLocation = await follow(router, "/?projectId=p");
    expect(homeLocation.pathname).toBe("/");
    expect(homeLocation.search).not.toHaveProperty("workspaceTab");

    await router.navigate({
      search: { projectId: "p", workspaceTab: "/training:one" },
      to: "/training",
    });
    const datasetsLocation = await follow(router, "/datasets?projectId=p");
    expect(datasetsLocation.pathname).toBe("/datasets");
    expect(datasetsLocation.search).not.toHaveProperty("workspaceTab");

    const stale = await follow(router, "/datasets?projectId=p&workspaceTab=%2Ftraining%3Aone");
    expect(stale.pathname).toBe("/datasets");
    expect(stale.search).not.toHaveProperty("workspaceTab");

    const experimentLocation = await follow(
      router,
      "/experiments/exp-1?projectId=p&workspaceTab=%2Ftraining%3Aone"
    );
    expect(experimentLocation.pathname).toBe("/experiments/exp-1");
    expect(experimentLocation.search).not.toHaveProperty("workspaceTab");
  });

  it("returns to the default section tab without inheriting the separate tab identity", async () => {
    const router = mount("/training?projectId=p&workspaceTab=%2Ftraining%3Aone");
    await router.load();
    const location = await follow(router, "/training?projectId=p&page=2#runs");
    expect(location.search.workspaceTab).toBeUndefined();
    expect(location.search.page).toBe(2);
    expect(location.hash).toBe("runs");
  });

  it("keeps a section's own tab id when that section's search changes", async () => {
    const router = mount("/training?projectId=p&workspaceTab=%2Ftraining%3Aone");
    await router.load();
    await router.navigate({
      search: (prev) => ({ ...prev, page: 2 }),
      to: "/training",
    });
    expect(router.state.location.pathname).toBe("/training");
    expect(router.state.location.search).toMatchObject({
      page: 2,
      workspaceTab: "/training:one",
    });
  });
});
