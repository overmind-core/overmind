// @vitest-environment jsdom
// covers: console-logic
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  createMemoryHistory,
  createRootRoute,
  createRouter,
  RouterProvider,
} from "@tanstack/react-router";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { TooltipProvider } from "@/components/ui/tooltip";
import type { AgentGraph, OnboardingMilestone } from "@/openapi";
import { recentPrompts } from "./contextual-prompts";
import { HomeQuickstart } from "./home-quickstart";

const projectId = "unscanned-project";
const graph: AgentGraph = {
  capabilities: [],
  edges: [],
  lastSyncedAt: null,
  project: projectId,
  repositorySnapshot: null,
};
const steps: OnboardingMilestone[] = [
  "overmind_installed",
  "agent_connected",
  "repository_synced",
].map((kind) => ({
  activityId: null,
  actorKind: null,
  actorName: null,
  assets: [],
  completedAt: null,
  kind,
  label: kind,
}));
const onPrompt = vi.fn();
function mount(data?: AgentGraph, milestones = steps, progress = [false, false, false, false]) {
  const id = data?.project ?? projectId;
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, staleTime: Infinity } },
  });
  client.setQueryData(["activity", "suggestions", id], { results: [] });
  if (data) {
    client.setQueryData(["agent-graph", id], data);
    client.setQueryData(["onboarding-milestones", id, "agent"], milestones);
    client.setQueryData(["datasets", "list", id, "inventory"], progress[0] ? [{ rows: 10 }] : []);
    client.setQueryData(["eval-sets", "setup", id], progress[1]);
    client.setQueryData(["finetuning-jobs", id, "setup"], progress[2]);
    client.setQueryData(["deployed-models", "setup", id], progress[3]);
  }
  const router = createRouter({
    history: createMemoryHistory({ initialEntries: ["/"] }),
    routeTree: createRootRoute({
      component: () => (
        <TooltipProvider>
          <HomeQuickstart onPrompt={onPrompt} projectId={id} />
        </TooltipProvider>
      ),
    }),
  });
  render(
    <QueryClientProvider client={client}>
      <RouterProvider router={router} />
    </QueryClientProvider>
  );
  return client;
}
afterEach(() => {
  cleanup();
  localStorage.removeItem(`home-setup:${projectId}`);
});

describe("Home agent quickstart", () => {
  it("uses recent activity for three unique, short suggestions", () => {
    const asset = { id: "data", kind: "dataset" as const, label: "Recent training data" };
    const prompts = recentPrompts([
      { assets: [asset, asset] },
      { assets: [{ ...asset, id: "eval", kind: "evaluation", label: "Latest evaluation" }] },
    ]);
    expect(prompts).toHaveLength(3);
    expect(new Set(prompts).size).toBe(3);
    expect(prompts[0]).toContain("Recent training data");
    expect(prompts[1]).toContain("Latest evaluation");
    expect(prompts.every((prompt) => prompt.length < 150)).toBe(true);
  });
  it("offers a project-scoped setup prompt and coding-agent action before a scan", async () => {
    mount(graph);
    await screen.findByLabelText("Setup prompt");
    expect(screen.getByLabelText("Setup prompt").textContent).toContain(projectId);
    expect(screen.getByLabelText("Setup prompt").textContent).toContain("/setup.md");
    expect(screen.getByRole("button", { name: "Copy prompt" })).toBeTruthy();
    const link = screen.getByRole("link", { name: "Open in Codex" });
    expect(decodeURIComponent(link.getAttribute("href") ?? "")).toContain(
      screen.getByLabelText("Setup prompt").textContent
    );
    expect(screen.getByRole("progressbar").getAttribute("aria-valuenow")).toBe("0");
  });

  it("shows only reported progress and labels the unreported stage as next", async () => {
    mount(
      graph,
      steps.map((step, i) => ({ ...step, completedAt: i === 0 ? new Date() : null }))
    );
    await screen.findByRole("progressbar");
    expect(Number(screen.getByRole("progressbar").getAttribute("aria-valuenow"))).toBeCloseTo(
      100 / 3
    );
    expect(screen.getByText("Next: agent_connected")).toBeTruthy();
  });

  it("replaces installation with the guide after an empty scan", async () => {
    mount({ ...graph, lastSyncedAt: new Date() });
    await screen.findByRole("region", { name: "Setup guide" });
    expect(screen.queryByRole("region", { name: "Agent quickstart" })).toBeNull();
  });

  it("shows the guide when the sync milestone arrives before the graph refresh", async () => {
    mount(
      graph,
      steps.map((step) => ({ ...step, completedAt: new Date() }))
    );
    await screen.findByRole("region", { name: "Setup guide" });
    expect(screen.queryByRole("region", { name: "Agent quickstart" })).toBeNull();
  });
  it("adds guide prompts to chat without marking the step complete", async () => {
    mount({ ...graph, lastSyncedAt: new Date() }, steps, [true, true, false, false]);
    fireEvent.click(await screen.findByRole("button", { name: "Train model" }));
    expect(onPrompt).toHaveBeenLastCalledWith(
      expect.objectContaining({ prompt: expect.stringContaining("training plan") })
    );
    expect(screen.getByRole("progressbar").getAttribute("aria-valuenow")).toBe("50");
  });
  it("requests an attachment with the dataset exploration prompt", async () => {
    mount({ ...graph, lastSyncedAt: new Date() });
    fireEvent.click(await screen.findByRole("button", { name: "Upload dataset" }));
    expect(onPrompt).toHaveBeenLastCalledWith({
      attach: true,
      prompt: "Explore the attached data and help me prepare it for model training.",
    });
  });
  it("replaces the completed guide with three editable chat suggestions", async () => {
    mount({ ...graph, lastSyncedAt: new Date() }, steps, [true, true, true, true]);
    const chip = await screen.findByRole("button", {
      name: "Help me compare my latest model results.",
    });
    fireEvent.click(chip);
    expect(onPrompt).toHaveBeenLastCalledWith({
      prompt: "Help me compare my latest model results.",
    });
    expect(screen.queryByRole("region", { name: "Setup guide" })).toBeNull();
  });

  it("opens completed projects directly to suggestions on a fresh load", async () => {
    mount({ ...graph, lastSyncedAt: new Date() }, steps, [true, true, true, true]);
    await screen.findByLabelText("Suggested prompts");
    cleanup();

    const reloaded = mount();
    await screen.findByLabelText("Suggested prompts");
    expect(reloaded.getQueryState(["agent-graph", projectId])?.fetchStatus).toBe("idle");
    expect(reloaded.getQueryState(["eval-sets", "setup", projectId])).toBeUndefined();
    expect(screen.queryByRole("region", { name: "Setup guide" })).toBeNull();
    cleanup();

    mount({ ...graph, project: "another-project" });
    await screen.findByRole("region", { name: "Agent quickstart" });
  });

  it("transitions to the guide when a scan completes while Home is open", async () => {
    const client = mount(graph);
    await screen.findByLabelText("Setup prompt");
    client.setQueryData(["agent-graph", projectId], { ...graph, lastSyncedAt: new Date() });
    await screen.findByRole("region", { name: "Setup guide" });
    await waitFor(() => expect(screen.queryByLabelText("Setup prompt")).toBeNull());
  });
});
