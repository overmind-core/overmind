// @vitest-environment jsdom
// @vitest-environment-options {"url":"http://localhost:5173"}
// covers: authentication

import {
  type AnyRoute,
  createMemoryHistory,
  createRootRoute,
  createRouter,
  RouterProvider,
} from "@tanstack/react-router";
import { cleanup, render, screen } from "@testing-library/react";
import { afterAll, afterEach, beforeAll, describe, expect, it, vi } from "vitest";

vi.mock("@clerk/clerk-react", () => ({
  SignIn: (props: Record<string, string>) => (
    <div data-flow={props.oauthFlow} data-next={props.forceRedirectUrl} data-testid="clerk" />
  ),
  SignUp: (props: Record<string, string>) => (
    <div data-flow={props.oauthFlow} data-next={props.forceRedirectUrl} data-testid="clerk" />
  ),
  useAuth: () => ({
    getToken: async () => null,
    isLoaded: true,
    isSignedIn: false,
    signOut: async () => {},
  }),
  useUser: () => ({ user: null }),
}));

const root = createRootRoute();
let routeTree: AnyRoute;
let AuthProvider: typeof import("@/contexts/auth-context").AuthProvider;

beforeAll(async () => {
  vi.stubEnv("VITE_CLERK_PUBLISHABLE_KEY", "pk_test_mobile");
  vi.stubEnv("VITE_SELF_HOSTED", "false");
  vi.resetModules();
  window.matchMedia ??= ((query: string) => ({
    addEventListener: () => {},
    matches: false,
    media: query,
    removeEventListener: () => {},
  })) as unknown as typeof window.matchMedia;
  const { Route } = await import("@/routes/login");
  ({ AuthProvider } = await import("@/contexts/auth-context"));
  routeTree = root.addChildren([
    Route.update({ getParentRoute: () => root, id: "/login", path: "/login" } as never),
  ]);
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  Reflect.deleteProperty(window.navigator, "maxTouchPoints");
  window.history.replaceState(null, "", "/");
});
// Test files on one worker share the environment.
afterAll(() => vi.unstubAllEnvs());

describe.each(["signin", "signup"])("%s OAuth handoff", (mode) => {
  it.each([
    ["iPhone", "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X)", 5, "redirect"],
    ["Android", "Mozilla/5.0 (Linux; Android 15) Chrome/130.0 Mobile", 5, "redirect"],
    [
      "iPad desktop mode",
      "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15) Version/18.0 Safari/605.1.15",
      5,
      "redirect",
    ],
    [
      "desktop Mac",
      "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15) Version/18.0 Safari/605.1.15",
      0,
      "popup",
    ],
    ["touchscreen Windows", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/130.0", 10, "popup"],
  ])("uses the intended browser flow on %s and preserves MCP consent", async (_, userAgent, maxTouchPoints, flow) => {
    vi.spyOn(window.navigator, "userAgent", "get").mockReturnValue(userAgent as string);
    Object.defineProperty(window.navigator, "maxTouchPoints", {
      configurable: true,
      value: maxTouchPoints,
    });
    const next = "/oauth/authorize?request=abc_123-xyz";
    const url = `/login?next=${encodeURIComponent(next)}${mode === "signup" ? "&mode=signup" : ""}`;
    window.history.replaceState(null, "", url);
    const router = createRouter({
      history: createMemoryHistory({ initialEntries: [url] }),
      routeTree,
    });
    render(
      <AuthProvider>
        <RouterProvider router={router} />
      </AuthProvider>
    );
    const clerk = await screen.findByTestId("clerk");
    expect(clerk.getAttribute("data-flow")).toBe(flow);
    expect(clerk.getAttribute("data-next")).toBe(next);
  });
});
