// @vitest-environment jsdom
// @vitest-environment-options {"url":"http://127.0.0.1:5173"}
// covers: authentication

import { QueryClientProvider } from "@tanstack/react-query";
import {
  createMemoryHistory,
  createRootRoute,
  createRoute,
  createRouter,
} from "@tanstack/react-router";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const auth = vi.hoisted(() => ({
  billingPending: false,
  current: {
    beginGuestSession: () => {},
    getToken: async () => null,
    isGuest: false,
    isLoaded: true,
    isSignedIn: false,
    refreshAuth: () => {},
    requestUpgrade: () => {},
    signOut: async () => {},
    user: null,
  } as Record<string, unknown>,
  listeners: new Set<() => void>(),
  onboardingComplete: true,
}));

vi.mock("@/contexts/auth-context", async () => {
  const { useSyncExternalStore } = await import("react");
  return {
    useAuthContext: () =>
      useSyncExternalStore(
        (cb) => {
          auth.listeners.add(cb);
          return () => auth.listeners.delete(cb);
        },
        () => auth.current
      ),
  };
});
// The self-hosted form is what these tests drive; local .env files must not flip it to Clerk.
vi.mock("@/config", async (importOriginal) => {
  const { config } = await importOriginal<typeof import("@/config")>();
  return { config: { ...config, clerkReady: false } };
});
vi.mock("@/hooks/use-query", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  useOnboardingStatus: () => ({
    data: { hasCompletedOnboarding: auth.onboardingComplete },
    isLoading: auth.billingPending,
  }),
}));
// The shell is out of scope here; only the auth gate and the login route run.
vi.mock("@/components/app-sidebar", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  AppSidebar: () => null,
}));
vi.mock("@/components/command-palette", () => ({ CommandPalette: () => null }));
vi.mock("@/components/datasets/workshop-sidebar", () => ({ WorkshopSidebar: () => null }));

import api from "@/client";
import { AuthRouter } from "@/components/auth-router";
import { getContext } from "@/integrations/tanstack-query";
import { safeNextPath } from "@/lib/auth-redirect";
import { Route as AuthRouteFile } from "@/routes/_auth";
import { Route as LoginRouteFile } from "@/routes/login";
import { Route as OnboardingRouteFile } from "@/routes/onboarding";

// The real gate and login route under a stub app: any other path is a protected page.
const root = createRootRoute();
const login = LoginRouteFile.update({
  getParentRoute: () => root,
  id: "/login",
  path: "/login",
} as never);
const gate = AuthRouteFile.update({ getParentRoute: () => root, id: "/_auth" } as never);
const home = createRoute({ component: () => null, getParentRoute: () => gate, path: "/" });
const page = createRoute({
  component: () => <p>Protected page</p>,
  getParentRoute: () => gate,
  path: "$",
});
const onboarding = OnboardingRouteFile.update({
  getParentRoute: () => root,
  id: "/onboarding",
  path: "/onboarding",
} as never);
const routeTree = root.addChildren([login, onboarding, gate.addChildren([home, page])]);

const replace = vi.fn();

function mount(initial: string) {
  const history = createMemoryHistory({ initialEntries: [initial] });
  const context = getContext();
  const router = createRouter({ context, history, routeTree });
  const view = () => (
    <QueryClientProvider client={context.queryClient}>
      <AuthRouter router={router} />
    </QueryClientProvider>
  );
  render(view());
  // jsdom's location is not spy-able and the memory history never touches it;
  // login reads origin/search/replace from it.
  vi.stubGlobal("location", {
    origin: "http://127.0.0.1:5173",
    replace,
    get search() {
      return history.location.search;
    },
  });
  return { history, router };
}

function setAuth(patch: Record<string, unknown>) {
  auth.current = { ...auth.current, ...patch };
  for (const notify of auth.listeners) notify();
}

beforeEach(() => {
  auth.billingPending = false;
  auth.onboardingComplete = true;
  getContext().queryClient.clear();
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe() {}
      unobserve() {}
      disconnect() {}
    }
  );
  window.matchMedia ??= ((query: string) => ({
    addEventListener: () => {},
    matches: false,
    media: query,
    removeEventListener: () => {},
  })) as unknown as typeof window.matchMedia;
  setAuth({ isGuest: false, isLoaded: true, isSignedIn: false });
  replace.mockReset();
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("auth redirect", () => {
  it("renders the signed-in workspace while billing settings are loading", async () => {
    setAuth({ isSignedIn: true });
    auth.billingPending = true;
    mount("/datasets");
    expect(await screen.findByText("Protected page")).toBeTruthy();
  });

  it("sends a signed-out visitor to login carrying the full destination, without a history entry", async () => {
    const { history, router } = mount("/datasets?x=1#frag");
    await waitFor(() => expect(router.state.location.pathname).toBe("/login"));
    expect(router.state.location.search).toMatchObject({ next: "/datasets?x=1#frag" });
    expect(history.length).toBe(1);
  });

  it("does not carry a next for the home page", async () => {
    const { router } = mount("/");
    await waitFor(() => expect(router.state.location.pathname).toBe("/login"));
    expect(router.state.location.search).not.toHaveProperty("next");
  });

  it("settles on login without redirect loops while signed out", async () => {
    const { router } = mount("/capabilities/abc?projectId=p1");
    await waitFor(() => expect(router.state.location.pathname).toBe("/login"));
    const settled = router.state.location.href;
    await new Promise((r) => setTimeout(r, 200));
    expect(router.state.location.href).toBe(settled);
    expect(replace).not.toHaveBeenCalled();
  });

  it("returns to the destination once signed in", async () => {
    const { router } = mount("/capabilities/abc?projectId=p1");
    await waitFor(() => expect(router.state.location.pathname).toBe("/login"));
    act(() => setAuth({ isSignedIn: true }));
    await waitFor(() => expect(router.state.location.href).toBe("/capabilities/abc?projectId=p1"));
    expect(replace).not.toHaveBeenCalled();
  });

  it("lands on login when the user signs out of a protected page", async () => {
    setAuth({ isSignedIn: true });
    const { router } = mount("/datasets");
    await waitFor(() => expect(router.state.location.pathname).toBe("/datasets"));
    act(() => setAuth({ isSignedIn: false }));
    await waitFor(() => expect(router.state.location.pathname).toBe("/login"));
    const settled = router.state.location.href;
    await new Promise((r) => setTimeout(r, 200));
    expect(router.state.location.href).toBe(settled);
    expect(replace).not.toHaveBeenCalled();
  });

  it("goes home when signed in at login without a destination", async () => {
    setAuth({ isSignedIn: true });
    const { router } = mount("/login");
    await waitFor(() => expect(router.state.location.pathname).toBe("/"));
    expect(replace).not.toHaveBeenCalled();
  });

  it("ignores an off-origin destination", async () => {
    const { router } = mount("/login?next=%2F%5Cevil.com");
    act(() => setAuth({ isSignedIn: true }));
    await waitFor(() => expect(router.state.location.pathname).toBe("/"));
    expect(replace).not.toHaveBeenCalled();
  });
});

describe("safeNextPath", () => {
  it.each(["/", "/a?b=1#c"])("keeps %s", (p) => expect(safeNextPath(p)).toBe(p));
  it.each([
    "/login",
    "/login?next=%2Flogin",
    "/login/",
    "/%6cogin",
    "//evil.com",
    "/\\evil.com",
    "/\t/evil.com",
    "https://evil.com",
    "evil.com",
    "",
    null,
    undefined,
  ])("rejects %j", (p) => expect(safeNextPath(p)).toBeNull());
});

describe("onboarding flow", () => {
  function setup() {
    setAuth({ isSignedIn: true });
    vi.spyOn(api.projects, "projectsList").mockResolvedValue({ count: 0, results: [] } as never);
    vi.spyOn(api.auth, "authOnboardingRetrieve").mockResolvedValue({
      status: "",
      step: "",
    } as never);
    return vi
      .spyOn(api.auth, "authOnboardingPartialUpdate")
      .mockImplementation(async ({ patchedUserOnboardingRequest } = {}) => {
        if (patchedUserOnboardingRequest?.status === "completed") auth.onboardingComplete = true;
        return patchedUserOnboardingRequest as never;
      });
  }

  it("routes an unfinished account through skippable steps, supports back, and completes without a project", async () => {
    const save = setup();
    auth.onboardingComplete = false;
    const { router } = mount("/");
    const choice = await screen.findByRole("button", { name: "Chat UI" });
    await waitFor(() => expect(choice.hasAttribute("disabled")).toBe(false));
    fireEvent.click(choice);
    expect(await screen.findByRole("heading", { name: "Connect your stack" })).toBeTruthy();
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Skip" }).hasAttribute("disabled")).toBe(false)
    );
    fireEvent.click(screen.getByRole("button", { name: "Skip" }));
    expect(await screen.findByRole("heading", { name: "Connect your coding agent" })).toBeTruthy();
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Back" }).hasAttribute("disabled")).toBe(false)
    );
    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    expect(await screen.findByRole("heading", { name: "Connect your stack" })).toBeTruthy();
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Skip" }).hasAttribute("disabled")).toBe(false)
    );
    fireEvent.click(screen.getByRole("button", { name: "Skip" }));
    expect(await screen.findByRole("heading", { name: "Connect your coding agent" })).toBeTruthy();
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Skip" }).hasAttribute("disabled")).toBe(false)
    );
    fireEvent.click(screen.getByRole("button", { name: "Skip" }));
    expect(await screen.findByRole("heading", { name: "Set up tracing" })).toBeTruthy();
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Finish" }).hasAttribute("disabled")).toBe(false)
    );
    fireEvent.click(screen.getByRole("button", { name: "Finish" }));
    await waitFor(() => expect(router.state.location.pathname).toBe("/"));
    expect(save).toHaveBeenLastCalledWith({
      patchedUserOnboardingRequest: { status: "completed", step: "tracing" },
    });
  });

  it("listens only for new traces in the chosen project and replaces the example rows on arrival", async () => {
    setup();
    vi.spyOn(api.projects, "projectsList").mockResolvedValue({
      count: 2,
      results: [
        { id: "other", name: "Other" },
        { id: "selected", name: "Support" },
      ],
    } as never);
    const checks: { project: string | null; since: number }[] = [];
    vi.stubGlobal("fetch", async (url: string, init: RequestInit) => {
      if (!String(url).includes("ListTraces")) throw new Error("Unexpected request");
      const raw =
        typeof init.body === "string"
          ? init.body
          : new TextDecoder().decode(init.body as Uint8Array);
      checks.push({
        project: new Headers(init.headers).get("X-Project-Id"),
        since: Number(JSON.parse(raw).receivedAtMsGte),
      });
      if (checks.length === 1) return Response.json({ rows: [], totalCount: "0" });
      return Response.json({
        rows: [
          {
            span: {
              durationNs: "115000000",
              name: "support.query",
              startTimeNs: "1000000000",
              statusCode: 2,
              traceId: "abc",
            },
          },
        ],
        totalCount: "1",
      });
    });
    const start = Date.now();
    mount("/onboarding?step=tracing&projectId=selected");
    expect(await screen.findByText("Listening for new traces")).toBeTruthy();
    expect(screen.getByText("Example data")).toBeTruthy();
    const link = screen.getByRole("link", { name: "Open in Codex" }) as HTMLAnchorElement;
    expect(new URL(link.href).searchParams.get("prompt")).toContain("project selected");
    await waitFor(() => expect(checks).toHaveLength(1));
    expect(checks[0].project).toBe("selected");
    expect(checks[0].since).toBeGreaterThanOrEqual(start);
    await act(async () => {
      await getContext().queryClient.refetchQueries({ queryKey: ["collector-traces", "selected"] });
    });
    expect(await screen.findByText("1 trace received")).toBeTruthy();
    expect(screen.getByText("support.query")).toBeTruthy();
    expect(screen.getByText("Error")).toBeTruthy();
    expect(screen.queryByText("Example data")).toBeNull();
    expect(checks[1]).toEqual(checks[0]);
  });

  it("keeps the current step when saving fails and lets the user retry", async () => {
    const save = setup();
    save.mockRejectedValueOnce(new Error("offline"));
    const { router } = mount("/onboarding?step=tracing");
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Finish" }).hasAttribute("disabled")).toBe(false)
    );
    fireEvent.click(screen.getByRole("button", { name: "Finish" }));
    expect(await screen.findByText("Could not save setup progress. Try again.")).toBeTruthy();
    expect(router.state.location.pathname).toBe("/onboarding");
    fireEvent.click(screen.getByRole("button", { name: "Finish" }));
    await waitFor(() => expect(router.state.location.pathname).toBe("/"));
  });

  it("reopens completed onboarding at the path chooser", async () => {
    setup();
    vi.spyOn(api.auth, "authOnboardingRetrieve").mockResolvedValue({
      status: "completed",
      step: "mcp",
    } as never);
    mount("/onboarding");
    expect(await screen.findByRole("button", { name: "CLI" })).toBeTruthy();
  });

  it("adds the CLI install step before integrations and preserves the path going back", async () => {
    setup();
    auth.onboardingComplete = false;
    mount("/onboarding");
    async function press(name: string) {
      const button = await screen.findByRole("button", { name });
      await waitFor(() => expect(button.hasAttribute("disabled")).toBe(false));
      fireEvent.click(button);
    }
    await press("CLI");
    expect(await screen.findByRole("button", { name: "Copy install command" })).toBeTruthy();
    await press("Continue");
    expect(await screen.findByRole("heading", { name: "Connect your stack" })).toBeTruthy();
    await press("Back");
    expect(await screen.findByRole("button", { name: "Copy install command" })).toBeTruthy();
    await press("Back");
    expect(await screen.findByRole("button", { name: "Chat UI" })).toBeTruthy();
  });
});
