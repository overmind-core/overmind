// @vitest-environment jsdom
// covers: console-logic
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  createMemoryHistory,
  createRootRoute,
  createRoute,
  createRouter,
  Outlet,
  RouterProvider,
} from "@tanstack/react-router";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.hoisted(() => vi.stubEnv("VITE_SELF_HOSTED", "true"));

import api, { setTokens } from "@/client";
import { SidebarProvider } from "@/components/ui/sidebar";
import { TooltipProvider } from "@/components/ui/tooltip";
import { AuthProvider } from "@/contexts/auth-context";
import { datasetsSearchSchema, trainingSearchSchema } from "@/lib/schemas";
import {
  clearStaleWorkspaceTab,
  retainWorkspaceTab,
  workspaceTabDestination,
  workspaceTabId,
} from "@/lib/workspace-navigation";
import { readWorkspaceTabs, visitWorkspaceTab, WorkspaceTabs } from "./workspace-tabs";

beforeEach(() => {
  sessionStorage.clear();
  setTokens(`test.${btoa(JSON.stringify({ user_id: "u" }))}.test`, "refresh", {
    email: "u@example.test",
    id: "u",
  });
  vi.spyOn(api.auth, "authMeRetrieve").mockResolvedValue({
    email: "u@example.test",
    id: "u",
  } as never);
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe() {}
      disconnect() {}
    }
  );
});
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

function mount(initial: string, shell = false) {
  const root = createRootRoute();
  const auth = createRoute({
    beforeLoad: ({ location }) => clearStaleWorkspaceTab(location),
    component: () =>
      shell ? (
        <SidebarProvider>
          <TooltipProvider>
            <WorkspaceTabs title="Section" />
          </TooltipProvider>
        </SidebarProvider>
      ) : (
        <Outlet />
      ),
    getParentRoute: () => root,
    id: "/_auth",
    search: { middlewares: [retainWorkspaceTab] },
  });
  const leaf = { component: () => null, getParentRoute: () => auth };
  const router = createRouter({
    context: { auth: { isLoaded: true, isSignedIn: true }, queryClient: new QueryClient() },
    history: createMemoryHistory({ initialEntries: [initial] }),
    routeTree: root.addChildren([
      auth.addChildren([
        createRoute({ ...leaf, path: "/" }),
        createRoute({ ...leaf, path: "/training", validateSearch: trainingSearchSchema }),
        createRoute({ ...leaf, path: "/datasets", validateSearch: datasetsSearchSchema }),
        createRoute({ ...leaf, path: "/datasets/$datasetId" }),
      ]),
    ]),
  });
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={queryClient}>
      <AuthProvider>
        <RouterProvider router={router} />
      </AuthProvider>
    </QueryClientProvider>
  );
  return router;
}

const go = async (router: ReturnType<typeof mount>, href: string) => {
  await act(async () => {
    await router.navigate(workspaceTabDestination(href));
  });
  return router.state.location;
};

describe("workspace tab identity", () => {
  it("keeps drill-down in its section tab and separates only explicitly opened tabs", () => {
    expect(workspaceTabId("/training", { groupId: "one" })).toBe("/training");
    expect(workspaceTabId("/datasets/one", {})).toBe("/datasets");
    expect(workspaceTabId("/capabilities/one", {})).toBe("/agent");
    expect(workspaceTabId("/", {})).toBe("home");
    expect(workspaceTabId("/training", { workspaceTab: "/training:one" })).toBe("/training:one");
    expect(workspaceTabId("/datasets", { workspaceTab: "/training:one" })).toBe("/datasets");
    const tab = { href: "/training?page=1", id: "/training", title: "Training" };
    expect(visitWorkspaceTab([tab], { ...tab, href: "/training?page=2" })).toEqual([
      { ...tab, href: "/training?page=2" },
    ]);
  });

  it("restores only safe tabs from the same project, with Home first", () => {
    const home = { href: "/?projectId=p", id: "home", pinned: true, title: "Home" };
    const saved = JSON.stringify([
      { href: "/datasets?projectId=p", id: "/datasets", title: "Data" },
      { href: "/training?projectId=q", id: "/training", title: "Other project" },
      { href: "//example.com", id: "/evil", title: "External" },
      { href: "/?projectId=p", id: "home", title: "Renamed home" },
    ]);
    expect(readWorkspaceTabs(saved, home).map((tab) => tab.id)).toEqual(["home", "/datasets"]);
    expect(readWorkspaceTabs("broken", home)).toEqual([home]);
  });
});

describe("workspace tab switches", () => {
  it("keeps a tab's own id while its section's search changes, and drops it on leaving", async () => {
    const router = mount("/training?projectId=p&workspaceTab=%2Ftraining%3Aone");
    await router.load();
    await act(async () => {
      await router.navigate({ search: (prev) => ({ ...prev, page: 2 }), to: "/training" });
    });
    expect(router.state.location.search).toMatchObject({ page: 2, workspaceTab: "/training:one" });
    expect((await go(router, "/datasets?projectId=p")).search).not.toHaveProperty("workspaceTab");
    const stale = await go(router, "/datasets?projectId=p&workspaceTab=%2Ftraining%3Aone");
    expect(stale.search).not.toHaveProperty("workspaceTab");
    const back = await go(router, "/training?projectId=p&page=2#runs");
    expect(back.search).toMatchObject({ page: 2 });
    expect(back.search).not.toHaveProperty("workspaceTab");
  });

  it("keeps Home pinned and selects a neighbour when the active tab closes", async () => {
    const router = mount("/?projectId=p", true);
    await router.load();
    await go(router, "/datasets?projectId=p");
    await go(router, "/training?projectId=p");
    const home = await screen.findByRole("tab", { name: "Home" });
    fireEvent.keyDown(home, { key: "Delete" });
    expect(screen.queryByRole("button", { name: "Close Home" })).toBeNull();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Close Section" }));
    });
    expect(router.state.location.pathname).not.toBe("/training");
    expect(screen.getAllByRole("tab")[0].textContent).toBe("Home");
  });

  it("renames only dataset tabs, and renames the dataset itself", async () => {
    const patch = vi
      .spyOn(api.datasets, "datasetsPartialUpdate")
      .mockResolvedValue({ id: "d1", name: "Support tickets" } as never);
    const router = mount("/datasets/d1?projectId=p", true);
    await router.load();
    fireEvent.doubleClick(await screen.findByRole("tab", { name: "Home" }));
    expect(screen.queryByRole("textbox")).toBeNull();
    fireEvent.keyDown(screen.getByRole("tab", { name: "Section" }), { key: "F2" });
    fireEvent.keyDown(screen.getByRole("textbox"), { key: "Escape" });
    expect(patch).not.toHaveBeenCalled();
    fireEvent.doubleClick(screen.getByRole("tab", { name: "Section" }));
    fireEvent.change(screen.getByRole("textbox"), { target: { value: "  Support tickets " } });
    await act(async () => {
      fireEvent.keyDown(screen.getByRole("textbox"), { key: "Enter" });
    });
    expect(patch).toHaveBeenCalledExactlyOnceWith({
      id: "d1",
      patchedDatasetRequest: { name: "Support tickets" },
    });
  });
});
