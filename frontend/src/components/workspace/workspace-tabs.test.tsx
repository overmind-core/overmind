// @vitest-environment jsdom
// covers: console-logic
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  createMemoryHistory,
  createRootRoute,
  createRoute,
  createRouter,
  isRedirect,
  RouterProvider,
} from "@tanstack/react-router";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.hoisted(() => vi.stubEnv("VITE_SELF_HOSTED", "true"));

import api, { setTokens } from "@/client";
import { SidebarProvider } from "@/components/ui/sidebar";
import { TooltipProvider } from "@/components/ui/tooltip";
import { AuthProvider } from "@/contexts/auth-context";
import { datasetsSearchSchema, projectIdSearchSchema } from "@/lib/schemas";
import {
  clearStaleWorkspaceTab,
  retainWorkspaceTab,
  workspaceTabId,
} from "@/lib/workspace-navigation";
import { readWorkspaceTabs, visitWorkspaceTab, WorkspaceTabs } from "./workspace-tabs";

describe("workspace tab identity", () => {
  it("groups drill-down under its section and separates only opened tabs", () => {
    expect(workspaceTabId("/", {})).toBe("home");
    expect(workspaceTabId("/datasets/one", {})).toBe("/datasets");
    expect(workspaceTabId("/capabilities/one", {})).toBe("/agent");
    expect(workspaceTabId("/training", { workspaceTab: "/training:one" })).toBe("/training:one");
    expect(workspaceTabId("/datasets", { workspaceTab: "/training:one" })).toBe("/datasets");
  });

  it("updates a visited tab in place", () => {
    const tab = { href: "/training?page=1", id: "/training", title: "Training" };
    const next = { ...tab, href: "/training?page=2" };
    expect(visitWorkspaceTab([tab], next)).toEqual([next]);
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

  it("keeps an opened tab's id until a navigation names another or leaves its section", () => {
    const search = { workspaceTab: "/training:one" };
    expect(retainWorkspaceTab({ next: () => ({}), search })).toEqual(search);
    expect(retainWorkspaceTab({ next: () => ({ workspaceTab: undefined }), search })).toEqual({
      workspaceTab: undefined,
    });
    const at = (pathname: string) => ({ hash: "", pathname, search });
    expect(() => clearStaleWorkspaceTab(at("/training"))).not.toThrow();
    try {
      clearStaleWorkspaceTab(at("/datasets"));
      expect.unreachable();
    } catch (error) {
      expect(isRedirect(error)).toBe(true);
    }
  });
});

it("drops a stale tab id from the URL in one redirect", async () => {
  let loads = 0;
  const root = createRootRoute();
  const auth = createRoute({
    beforeLoad: ({ location }) => {
      if (++loads > 3) throw new Error("redirect loop");
      clearStaleWorkspaceTab(location);
    },
    getParentRoute: () => root,
    id: "/_auth",
    search: { middlewares: [retainWorkspaceTab] },
    validateSearch: projectIdSearchSchema,
  });
  const datasets = createRoute({
    getParentRoute: () => auth,
    path: "/datasets",
    validateSearch: datasetsSearchSchema,
  });
  const router = createRouter({
    history: createMemoryHistory({ initialEntries: ["/datasets?workspaceTab=%2Ftraining%3Aone"] }),
    routeTree: root.addChildren([auth.addChildren([datasets])]),
  });
  await router.load();
  expect(router.state.location.search).toMatchObject({ workspaceTab: "" });
  expect(loads).toBe(2);
});

describe("workspace tab strip", () => {
  beforeEach(() => {
    sessionStorage.clear();
    setTokens(`t.${btoa(JSON.stringify({ user_id: "u" }))}.t`, "r", { email: "u@x.test", id: "u" });
    vi.spyOn(api.auth, "authMeRetrieve").mockResolvedValue({ email: "u@x.test", id: "u" } as never);
    vi.stubGlobal("CSS", { escape: (value: string) => value });
    vi.stubGlobal("matchMedia", () => ({
      addEventListener() {},
      matches: false,
      removeEventListener() {},
    }));
    vi.stubGlobal(
      "ResizeObserver",
      class {
        observe() {}
        unobserve() {}
        disconnect() {}
      }
    );
  });
  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  async function mount(...hrefs: string[]) {
    const root = createRootRoute({
      component: () => (
        <SidebarProvider>
          <TooltipProvider>
            <WorkspaceTabs title="Section" />
          </TooltipProvider>
        </SidebarProvider>
      ),
    });
    const paths = ["/", "/training", "/datasets", "/datasets/$datasetId"];
    const router = createRouter({
      history: createMemoryHistory({ initialEntries: [hrefs[0]] }),
      routeTree: root.addChildren(
        paths.map((path) => createRoute({ getParentRoute: () => root, path }))
      ),
    });
    render(
      <QueryClientProvider
        client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
      >
        <AuthProvider>
          <RouterProvider router={router} />
        </AuthProvider>
      </QueryClientProvider>
    );
    for (const href of hrefs.slice(1)) await act(() => router.history.push(href));
    await screen.findByRole("tab", { name: "Home" });
    return router;
  }

  it("keeps Home pinned and selects a neighbour when the active tab closes", async () => {
    const router = await mount("/?projectId=p", "/datasets?projectId=p", "/training?projectId=p");
    expect(screen.queryByRole("button", { name: "Close Home" })).toBeNull();
    await act(async () =>
      fireEvent.click(screen.getAllByRole("button", { name: "Close Section" }).at(-1)!)
    );
    expect(router.state.location.pathname).not.toBe("/training");
    expect(screen.getAllByRole("tab")[0].textContent).toBe("Home");
  });

  it("renames only dataset tabs, and renames the dataset itself", async () => {
    const patch = vi
      .spyOn(api.datasets, "datasetsPartialUpdate")
      .mockResolvedValue({ id: "d1", name: "Support tickets" } as never);
    await mount("/datasets/d1?projectId=p");
    fireEvent.doubleClick(screen.getByRole("tab", { name: "Home" }));
    expect(screen.queryByRole("textbox")).toBeNull();
    fireEvent.doubleClick(screen.getByRole("tab", { name: "Section" }));
    fireEvent.change(screen.getByRole("textbox"), { target: { value: "  Support tickets " } });
    await act(async () => fireEvent.keyDown(screen.getByRole("textbox"), { key: "Enter" }));
    expect(patch).toHaveBeenCalledExactlyOnceWith({
      id: "d1",
      patchedDatasetRequest: { name: "Support tickets" },
    });
  });
});
