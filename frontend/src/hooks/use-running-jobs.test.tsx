// @vitest-environment jsdom
// covers: console-logic
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  createMemoryHistory,
  createRootRoute,
  createRouter,
  RouterProvider,
} from "@tanstack/react-router";
import { act, cleanup, render } from "@testing-library/react";
import { afterAll, afterEach, beforeEach, expect, it, vi } from "vitest";

vi.hoisted(() => vi.stubEnv("VITE_SELF_HOSTED", "true"));

import api, { setTokens } from "@/client";
import { AuthProvider } from "@/contexts/auth-context";
import { acknowledgeLaunchedTab, currentLaunchedTabs } from "@/lib/launched-tabs";
import type { FinetuningJobList } from "@/openapi";
import { useRunningJobs } from "./use-running-jobs";

let jobs: FinetuningJobList[];
let client: QueryClient;
const job = (status: FinetuningJobList["status"]): FinetuningJobList =>
  ({
    createdAt: new Date(),
    groupId: "group",
    id: "job",
    name: "Train candidate",
    status,
  }) as FinetuningJobList;
const page = <T,>(results: T[]) => ({ count: results.length, next: null, previous: null, results });

beforeEach(() => {
  vi.useFakeTimers();
  for (const tab of currentLaunchedTabs()) acknowledgeLaunchedTab(tab.id);
  sessionStorage.clear();
  localStorage.clear();
  setTokens(`test.${btoa(JSON.stringify({ user_id: "user" }))}.test`, "refresh", {
    email: "user@example.test",
    id: "user",
  });
  jobs = [];
  vi.spyOn(api.auth, "authMeRetrieve").mockResolvedValue({
    email: "user@example.test",
    id: "user",
  } as never);
  vi.spyOn(api.finetuningJobs, "finetuningJobsList").mockImplementation(async () => page(jobs));
  vi.spyOn(api.evalRuns, "evalRunsList").mockResolvedValue(page([]));
  vi.spyOn(api.nativeEvaluations, "nativeEvaluationsList").mockResolvedValue(page([]));
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
});

afterEach(() => {
  cleanup();
  client.clear();
  vi.restoreAllMocks();
  vi.useRealTimers();
});
// Test files on one worker share the environment.
afterAll(() => vi.unstubAllEnvs());

async function mount() {
  function Watcher() {
    useRunningJobs("project");
    return null;
  }
  const root = createRootRoute({ component: Watcher });
  const router = createRouter({
    history: createMemoryHistory({ initialEntries: ["/"] }),
    routeTree: root,
  });
  await act(async () => {
    render(
      <QueryClientProvider client={client}>
        <AuthProvider>
          <RouterProvider router={router} />
        </AuthProvider>
      </QueryClientProvider>
    );
    await router.load();
    await vi.advanceTimersByTimeAsync(1);
  });
  await act(async () => {
    await vi.advanceTimersByTimeAsync(1);
  });
}

it("restores a running job tab on first load without reopening an acknowledged tab", async () => {
  jobs = [job("running")];
  await mount();
  expect(currentLaunchedTabs()).toHaveLength(1);
  expect(currentLaunchedTabs()[0].href).toContain("groupId=group");
  acknowledgeLaunchedTab(currentLaunchedTabs()[0].id);
  await act(async () => {
    await vi.advanceTimersByTimeAsync(15_000);
  });
  expect(currentLaunchedTabs()).toEqual([]);
});

it("keeps discovering new agent jobs and opens the tab only when execution starts", async () => {
  await mount();
  expect(currentLaunchedTabs()).toEqual([]);
  jobs = [job("preparing")];
  await act(async () => {
    await vi.advanceTimersByTimeAsync(15_000);
  });
  expect(api.finetuningJobs.finetuningJobsList).toHaveBeenCalledTimes(2);
  expect(currentLaunchedTabs()).toEqual([]);
  jobs = [job("running")];
  await act(async () => {
    await vi.advanceTimersByTimeAsync(5_000);
  });
  expect(currentLaunchedTabs()).toHaveLength(1);
});
