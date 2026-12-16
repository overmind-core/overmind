// @vitest-environment jsdom
// covers: console-logic
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { AgentSubscription, AgentTaskDetail } from "@/openapi";
import { TaskPool } from "./task-pool";
import { TriggerList } from "./trigger-list";

vi.mock("@tanstack/react-router", () => ({
  Link: ({ children, ...props }: { children: React.ReactNode }) => <a {...props}>{children}</a>,
  useNavigate: () => vi.fn(),
}));

afterEach(cleanup);

function makeTask(overrides: Partial<AgentTaskDetail>): AgentTaskDetail {
  return {
    actions: [],
    activity: [],
    agent: "agent-1",
    createdAt: new Date(),
    decisions: [],
    id: "task-1",
    name: "Triage Agent",
    objective: "Check failed traces",
    parent: null,
    project: "proj-1",
    result: {},
    state: "succeeded",
    ...overrides,
  };
}

describe("TaskPool", () => {
  it("keeps blocked rows visible and folds completed tasks behind a disclosure", () => {
    const onRecover = vi.fn();
    render(
      <TaskPool
        onRecover={onRecover}
        tasks={[
          makeTask({
            id: "t-blocked",
            objective: "Replay failing traces",
            result: { summary: "Rate limit hit" },
            state: "blocked",
          }),
          makeTask({ id: "t-running", objective: "Scan latest deploy", state: "running" }),
          makeTask({ id: "t-done", objective: "Archive baseline", state: "succeeded" }),
        ]}
      />
    );

    expect(screen.getByText("1 of 3 done")).toBeTruthy();
    expect(screen.getByText("Rate limit hit")).toBeTruthy();
    expect(screen.getByText("Scan latest deploy")).toBeTruthy();

    const foldButton = screen.getByRole("button", { name: /1 done/i });
    expect(foldButton.getAttribute("aria-expanded")).toBe("false");
    fireEvent.click(foldButton);
    expect(foldButton.getAttribute("aria-expanded")).toBe("true");
    expect(screen.getByText("Archive baseline")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Recover" }));
    expect(onRecover).toHaveBeenCalledTimes(1);
  });
});

describe("TriggerList", () => {
  const baseTrigger: AgentSubscription = {
    agent: "agent-1",
    enabled: true,
    everySeconds: 3600,
    filters: {},
    id: "sub-1",
    name: "Hourly trace check",
    nextAt: new Date(Date.now() + 12 * 60_000),
    objective: "Check for error spikes over the last hour",
    objectiveRecord: "obj-1",
    owner: "user-1",
    project: "proj-1",
    source: "schedule",
  };

  it("supports creating a trigger, taking over an unowned trigger, and running manually", async () => {
    const onCreate = vi.fn().mockResolvedValue(undefined);
    const onToggle = vi.fn().mockResolvedValue(undefined);
    const onTakeOwnership = vi.fn().mockResolvedValue(undefined);
    const onRunManual = vi.fn().mockResolvedValue(undefined);

    render(
      <TriggerList
        agentEnabled
        onCreate={onCreate}
        onRunManual={onRunManual}
        onTakeOwnership={onTakeOwnership}
        onToggle={onToggle}
        triggers={[
          baseTrigger,
          { ...baseTrigger, id: "sub-2", name: "Webhook alert", owner: "", source: "webhook" },
        ]}
      />
    );

    expect(screen.getByText(/2 on\./)).toBeTruthy();
    expect(screen.getByText(/needs an active owner to fire/i)).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Take over" }));
    await waitFor(() => expect(onTakeOwnership).toHaveBeenCalledTimes(1));

    // Open "+ Add trigger" menu via keyboard (Radix DropdownMenu opens on pointerDown / Enter)
    fireEvent.keyDown(screen.getByRole("button", { name: /Add trigger/i }), { key: "Enter" });
    fireEvent.click(await screen.findByRole("menuitem", { name: /Schedule/i }));
    fireEvent.change(screen.getByLabelText("Task when triggered"), {
      target: { value: "Audit latency regressions" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Create trigger" }));
    await waitFor(() =>
      expect(onCreate).toHaveBeenCalledWith({
        everySeconds: 3600,
        objective: "Audit latency regressions",
        source: "schedule",
      })
    );

    // Run manually drawer
    fireEvent.click(screen.getByRole("button", { name: "Run" }));
    fireEvent.change(screen.getByLabelText("Manual task prompt"), {
      target: { value: "Check latest deploy now" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Start run" }));
    await waitFor(() => expect(onRunManual).toHaveBeenCalledWith("Check latest deploy now"));
  });
});
