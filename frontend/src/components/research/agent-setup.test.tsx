// @vitest-environment jsdom
// covers: console-logic
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { BotActivity } from "@/components/workspace/bot-activity";
import { AgentSetup } from "./agent-setup";

const api = vi.hoisted(() => ({
  create: vi.fn(),
  retrieve: vi.fn(),
  task: vi.fn(),
  tasks: vi.fn(),
  triggers: vi.fn(),
}));
vi.mock("@/client", () => ({
  default: {
    agentSubscriptions: { agentSubscriptionsList: api.triggers },
    agentTasks: { agentTasksList: api.tasks },
    managedAgents: {
      managedAgentsCreate: api.create,
      managedAgentsRetrieve: api.retrieve,
      managedAgentsTasksCreate: api.task,
      managedAgentsTasksList: api.tasks,
    },
  },
}));
afterEach(() => {
  cleanup();
  vi.resetAllMocks();
});
const saved = {
  goal: "Evaluate",
  icon: "eval",
  id: "saved-agent",
  name: "Quality",
};
function setup() {
  const opened = vi.fn();
  const client = new QueryClient({
    defaultOptions: { mutations: { retry: false }, queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <AgentSetup onCreated={opened} projectId="project" />
    </QueryClientProvider>
  );
  return { client, opened };
}
function toGoal() {
  fireEvent.click(screen.getByRole("radio", { name: /Evaluate an agent/ }));
  fireEvent.click(screen.getByRole("button", { name: "Continue" }));
  fireEvent.change(screen.getByRole("textbox", { name: "Name" }), { target: { value: "Quality" } });
  fireEvent.click(screen.getByRole("button", { name: "Continue" }));
}
it("keeps setup on screen and retries an uncertain save without duplicating the agent", async () => {
  api.create.mockRejectedValueOnce(new Error("Connection lost")).mockResolvedValue(saved);
  api.retrieve.mockResolvedValue(saved);
  const { client, opened } = setup();
  toGoal();
  fireEvent.change(screen.getByRole("textbox", { name: "What should this agent do?" }), {
    target: { value: "Review quality daily" },
  });
  fireEvent.click(screen.getByRole("button", { name: "Back" }));
  expect((screen.getByRole("textbox", { name: "Name" }) as HTMLInputElement).value).toBe("Quality");
  fireEvent.click(screen.getByRole("button", { name: "Continue" }));
  expect(
    (screen.getByRole("textbox", { name: "What should this agent do?" }) as HTMLTextAreaElement)
      .value
  ).toBe("Review quality daily");
  fireEvent.click(screen.getByRole("button", { name: "Create agent" }));
  await screen.findByText("Connection lost");
  fireEvent.click(screen.getByRole("button", { name: "Create agent" }));
  await waitFor(() => expect(opened).toHaveBeenCalledWith(saved.id));
  const request = api.create.mock.calls[0][0];
  expect(request.managedAgentCreateRequest).toEqual({
    goal: "Review quality daily",
    icon: "eval",
    name: "Quality",
    project: "project",
    requestKey: expect.any(String),
  });
  expect(api.create.mock.calls[1][0]).toEqual(request);
  client.clear();
});

it("requires a name and goal for a custom agent", () => {
  const { client } = setup();
  fireEvent.click(screen.getByRole("button", { name: "Continue" }));
  expect((screen.getByRole("button", { name: "Continue" }) as HTMLButtonElement).disabled).toBe(
    true
  );
  fireEvent.change(screen.getByRole("textbox", { name: "Name" }), { target: { value: "Custom" } });
  fireEvent.click(screen.getByRole("button", { name: "Continue" }));
  expect((screen.getByRole("button", { name: "Create agent" }) as HTMLButtonElement).disabled).toBe(
    true
  );
  expect(api.create).not.toHaveBeenCalled();
  client.clear();
});

it("retries an uncertain task submission with its original request key", async () => {
  api.tasks.mockResolvedValue({ results: [] });
  api.retrieve.mockResolvedValue({ ...saved, enabled: true });
  api.triggers.mockResolvedValue({ results: [] });
  api.task
    .mockRejectedValueOnce(new Error("Connection lost"))
    .mockResolvedValueOnce({ id: "task" });
  const client = new QueryClient({
    defaultOptions: { mutations: { retry: false }, queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <BotActivity agentId="saved-agent" projectId="project" />
    </QueryClientProvider>
  );
  fireEvent.change(screen.getByLabelText("Give this bot a task"), {
    target: { value: "Validate the dataset" },
  });
  fireEvent.click(screen.getByRole("button", { name: "Send task" }));
  await screen.findByText("Connection lost");
  fireEvent.click(screen.getByRole("button", { name: "Send task" }));
  await waitFor(() => expect(api.task).toHaveBeenCalledTimes(2));
  expect(api.task.mock.calls[1][0]).toEqual(api.task.mock.calls[0][0]);
  await waitFor(() =>
    expect((screen.getByLabelText("Give this bot a task") as HTMLTextAreaElement).value).toBe("")
  );
  client.clear();
});
