// @vitest-environment jsdom
// covers: console-logic
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

const navigate = vi.hoisted(() => vi.fn());

import { embedInlineRefs } from "@/components/ai-components/inline-refs";
import { hasLiveWork } from "@/hooks/use-live-detail";
import { type AgentTaskDetail, AgentTaskDetailToJSON } from "@/openapi";
import { AgentTaskActivity } from "./agent-task-activity";

vi.mock("@tanstack/react-router", () => ({
  defaultParseSearch: (search: string) => Object.fromEntries(new URLSearchParams(search)),
  Link: ({
    children,
    search,
    to,
  }: {
    children: React.ReactNode;
    search?: Record<string, string>;
    to?: string;
  }) => {
    const query = search
      ? new URLSearchParams(
          Object.entries(search).flatMap(([key, value]) => (value ? [[key, value]] : []))
        ).toString()
      : "";
    return (
      <a href={`${typeof to === "string" ? to : "#"}${query ? `?${query}` : ""}`}>{children}</a>
    );
  },
  useNavigate: () => navigate,
}));

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

it("shows specialist tool-call rows and keeps raw JSON behind Raw", () => {
  const base: AgentTaskDetail = {
    actions: [],
    activity: [],
    agent: null,
    createdAt: new Date(),
    decisions: [],
    id: "lead",
    name: "Overmind",
    objective: "Check an incident",
    parent: null,
    project: "project",
    result: {},
    state: "waiting",
  };
  const action = {
    createdAt: base.createdAt,
    id: "delegate",
    operation: "delegate",
    result: { task: "child" },
    state: "succeeded",
  };
  render(
    <AgentTaskActivity
      onUpdate={async () => undefined}
      tasks={[
        { ...base, actions: [action] },
        {
          ...base,
          actions: [{ ...action, id: "read", operation: "inspect_signals", result: { count: 3 } }],
          agent: "analyst",
          decisionState: "calling",
          id: "child",
          name: "Analyst",
          parent: base.id,
          state: "running",
        },
      ]}
    />
  );

  expect(screen.getAllByText("Analyst").length).toBeGreaterThan(0);
  expect(screen.queryByText("via Overmind")).toBeNull();
  expect(
    [...document.querySelectorAll("[data-slot='thinking-state-eye']")].some((eye) =>
      eye.getAttribute("src")?.includes("thinking-eye.gif")
    )
  ).toBe(true);
  expect(screen.getAllByText("Signals").length).toBeGreaterThan(0);
  expect(screen.getAllByText("3").length).toBeGreaterThan(0);
  expect(screen.queryByRole("button", { name: "Raw" })).toBeNull();
});

it("tracks the launched job through setup and training with the agent collapsed", async () => {
  const base: AgentTaskDetail = {
    actions: [],
    activity: [],
    agent: "agent-1",
    createdAt: new Date(),
    decisions: [],
    id: "lead",
    name: "Overmind",
    objective: "Prepare the Titanic split and train on it.",
    parent: null,
    project: "project",
    result: {},
    state: "waiting",
  };
  const child: AgentTaskDetail = {
    ...base,
    actions: [
      {
        createdAt: base.createdAt,
        id: "lookup",
        operation: "query_dataset_version",
        result: { kind: "cell", total: 1 },
        state: "succeeded",
      },
      {
        createdAt: base.createdAt,
        id: "train",
        operation: "train_model",
        result: { job: "f2834c22-ea4f-401b-958c-b0c37b0a9ea1", model: "titanic" },
        state: "running",
      },
    ],
    id: "child",
    name: "Data",
    objective: "Publish the train and development partitions.",
    parent: "lead",
    state: "running",
  };
  const client = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity } } });
  const key = ["finetuning-job", child.actions[1].result.job];
  const record = {
    base_model: "Base",
    events: [],
    id: key[1],
    name: "Titanic classifier",
    progress: { total_steps: 48, trained_steps: 12 },
    status: "running",
  };
  vi.stubGlobal(
    "fetch",
    async (input: RequestInfo | URL) =>
      new Response(
        String(input).endsWith(`/${key[1]}/live/`)
          ? `data: ${JSON.stringify({ record, type: "detail" })}\n\n`
          : "",
        { headers: { "Content-Type": "text/event-stream" } }
      )
  );
  client.setQueryData(key, {
    baseModel: "Base",
    name: "Titanic classifier",
    progress: {
      preparation: { completed_rows: 20, stage: "tokenizing", state: "running", total_rows: 40 },
    },
    status: "preparing",
  });
  render(
    <QueryClientProvider client={client}>
      <AgentTaskActivity
        onUpdate={async () => undefined}
        tasks={[{ ...base, result: { participants: [AgentTaskDetailToJSON(child)] } }]}
      />
    </QueryClientProvider>
  );

  expect(screen.getAllByText("Data").length).toBeGreaterThan(0);
  expect(screen.queryByText("Kind")).toBeNull();
  expect(screen.queryByText("Total")).toBeNull();
  expect(screen.getByRole("button", { name: "Training job" })).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Data" }));
  expect(screen.getByRole("progressbar", { name: "Tokenizing" })).toBeTruthy();
  expect(screen.getByText("20 / 40 rows")).toBeTruthy();
  expect(
    (await screen.findByRole("progressbar", { name: "Training progress" })).getAttribute(
      "aria-valuenow"
    )
  ).toBe("25");
  fireEvent.click(screen.getByRole("button", { name: /open training run/i }));
  expect(navigate.mock.calls.at(-1)?.[0].search.job).toBe(key[1]);
});

it("renders the research report body without a collapsed note", () => {
  const task: AgentTaskDetail = {
    actions: [],
    activity: [],
    agent: "agent-1",
    createdAt: new Date(),
    decisions: [],
    id: "done-run",
    name: "Overmind",
    objective: "Assess newly listed model",
    parent: null,
    project: "project",
    result: {
      summary:
        "Release: Meta Muse Ember 1.1 is listed in the catalogue. Extra detail that should stay collapsed.\n\nImplication: Candidate alternative only, not verified for production.",
    },
    state: "succeeded",
  };

  render(<AgentTaskActivity onUpdate={async () => undefined} tasks={[task]} />);

  expect(screen.getByText("Assess newly listed model")).toBeTruthy();
  expect(screen.getByText(/Meta Muse Ember 1\.1 is listed in the catalogue\./)).toBeTruthy();
  expect(screen.getByText(/Extra detail that should stay collapsed/)).toBeTruthy();
  expect(screen.queryByRole("button", { name: /Full note/i })).toBeNull();
});

it("embeds clickable entity links that open in a new tab", () => {
  const task: AgentTaskDetail = {
    actions: [
      {
        createdAt: new Date(),
        id: "b95415c2-14c0-4362-b3bb-adfdcd09391e",
        operation: "read_project_records",
        result: { total: 1 },
        state: "succeeded",
      },
    ],
    activity: [],
    agent: "agent-1",
    createdAt: new Date(),
    decisions: [],
    id: "done-run",
    name: "Improve a model",
    objective: "Train a replacement model",
    parent: null,
    project: "project",
    result: {
      summary: [
        "Saved dataset: dataset:9e9bad57-51b7-4db6-9721-649b8024ffb7 — “Model call cases”.",
        "Exact training version: cell:c50ba9d6-e99d-481e-a99a-f4e41eb812d3 — “Frozen train”; 7 rows.",
        "Training run: training_run:11111111-1111-1111-1111-111111111111.",
        "Evidence chain: b95415c2-14c0-4362-b3bb-adfdcd09391e reads the run.",
        "Foundation path modal/ft-11111111-1111-1111-1111-111111111111-0ea8b431/final.",
      ].join("\n"),
    },
    state: "succeeded",
    traceId: "trace-abc",
  };

  render(<AgentTaskActivity onUpdate={async () => undefined} tasks={[task]} />);

  expect(screen.queryByRole("region", { name: "Sources" })).toBeNull();
  const linked = embedInlineRefs(task.result.summary as string, [], task.project);
  expect(linked).toContain("/datasets/9e9bad57-51b7-4db6-9721-649b8024ffb7?");
  expect(linked).toContain("cell=c50ba9d6-e99d-481e-a99a-f4e41eb812d3");
  expect(linked).toContain("job=11111111-1111-1111-1111-111111111111");
  expect(linked).toContain("b95415c2-14c0-4362-b3bb-adfdcd09391e reads the run");
  expect(linked).toContain("modal/ft-11111111-1111-1111-1111-111111111111-0ea8b431/final");
  expect(linked).not.toContain("dataset:9e9bad57");
  expect(linked).not.toContain("training_run:");
  expect(screen.getByRole("button", { name: "Model call cases" })).toBeTruthy();
  expect(screen.getByRole("button", { name: "Frozen train" })).toBeTruthy();
  expect(screen.getByRole("button", { name: "Training run" })).toBeTruthy();
  expect(screen.queryByRole("button", { name: "Read project records" })).toBeNull();
  const traceLink = screen.getByRole("link", { name: "Trace" });
  expect(traceLink.getAttribute("href")).toContain("workspaceTab=%2Fobservability%3A");
});

it("does not ask a person to recover a blocked run", () => {
  const task: AgentTaskDetail = {
    actions: [
      {
        createdAt: new Date(),
        id: "step-1",
        operation: "query_traces",
        result: { rows: 12 },
        state: "succeeded",
      },
    ],
    activity: [],
    agent: "agent-1",
    createdAt: new Date(),
    decisions: [],
    id: "blocked-run",
    name: "Support Analyst",
    objective: "Investigate spike",
    parent: null,
    project: "project",
    result: { reason: "model_outcome_unknown", summary: "Provider response timed out" },
    state: "blocked",
  };

  render(<AgentTaskActivity onUpdate={async () => undefined} tasks={[task]} />);

  expect(screen.queryByRole("button", { name: "Reconcile and retry" })).toBeNull();
  expect(screen.queryByRole("button", { name: "Recover run" })).toBeNull();
  expect(screen.queryByText("Resume from the last recorded step.")).toBeNull();
});

it("closes a finished agent stretch and opens the next one underneath", () => {
  const base: AgentTaskDetail = {
    actions: [],
    activity: [],
    agent: "data",
    createdAt: new Date("2026-12-15T12:00:00Z"),
    decisions: [],
    id: "lead",
    name: "Overmind",
    objective: "Prepare and train.",
    parent: null,
    project: "project",
    result: {},
    state: "waiting",
  };
  const finished: AgentTaskDetail = {
    ...base,
    actions: [
      {
        createdAt: new Date("2026-12-15T12:01:00Z"),
        id: "prep",
        operation: "prepare_dataset",
        result: { summary: "Split published" },
        state: "succeeded",
      },
    ],
    createdAt: new Date("2026-12-15T12:01:00Z"),
    id: "data-1",
    name: "Data",
    parent: "lead",
    state: "cancelled",
  };
  const next: AgentTaskDetail = {
    ...base,
    actions: [
      {
        createdAt: new Date("2026-12-15T12:02:00Z"),
        id: "workspace",
        operation: "execute_workspace",
        result: { summary: "Checking the pinned table" },
        state: "running",
      },
    ],
    createdAt: new Date("2026-12-15T12:02:00Z"),
    id: "data-2",
    name: "Data",
    parent: "lead",
    state: "waiting",
  };

  render(
    <AgentTaskActivity
      onUpdate={async () => undefined}
      tasks={[
        {
          ...base,
          result: { participants: [AgentTaskDetailToJSON(finished), AgentTaskDetailToJSON(next)] },
        },
      ]}
    />
  );

  expect(screen.queryByText("Split published")).toBeNull();
  expect(screen.getAllByText("Checking the pinned table").length).toBeGreaterThan(0);
  const flow = [
    ...document.querySelectorAll("[data-slot='delegation-handoff'], [data-slot='agent-turn']"),
  ];
  expect(flow.map((node) => node.getAttribute("data-slot"))).toEqual([
    "agent-turn",
    "agent-turn",
    "agent-turn",
  ]);
  expect(flow[1]?.getAttribute("data-state")).toBe("closed");
  expect(flow[2]?.getAttribute("data-state")).toBe("live");
});

it("aggregates consecutive repeats of the same tool", () => {
  const at = new Date("2026-12-15T12:00:00Z");
  const task: AgentTaskDetail = {
    actions: ["Read the first pass", "Read the second pass", "Read the third pass"].map(
      (summary, index) => ({
        createdAt: new Date(at.getTime() + index * 1000),
        id: `workspace-${index}`,
        operation: "execute_workspace",
        result: { summary },
        state: "succeeded" as const,
      })
    ),
    activity: [
      {
        createdAt: at,
        id: 1,
        kind: "plan_updated",
        payload: { summary: "The split is ready to check." },
      },
    ],
    agent: "data",
    createdAt: at,
    decisions: [],
    id: "data",
    name: "Data",
    objective: "Prepare the split.",
    parent: null,
    project: "project",
    result: {},
    state: "running",
  };

  render(<AgentTaskActivity onUpdate={async () => undefined} tasks={[task]} />);

  expect(screen.getByText("The split is ready to check.")).toBeTruthy();
  expect(screen.getAllByText("Execute workspace")).toHaveLength(1);
  expect(screen.getByText("3")).toBeTruthy();
  expect(screen.getAllByText("Read the third pass").length).toBeGreaterThan(0);
  expect(screen.queryByText("Read the first pass")).toBeNull();
  expect(screen.queryByText("Read the second pass")).toBeNull();
});

it("shows the latest plan above the activity and updates completed steps", () => {
  const at = new Date("2026-12-15T12:00:00Z");
  const base: AgentTaskDetail = {
    actions: [
      {
        createdAt: at,
        id: "read",
        operation: "read_project_records",
        result: { total: 1 },
        state: "succeeded",
      },
    ],
    activity: [
      {
        createdAt: at,
        id: 1,
        kind: "plan_updated",
        payload: {
          assignments: [
            {
              agent_id: "data-agent",
              key: "prepare",
              obligation_ids: [{ key: "prep", revision: 1 }],
              revision: 1,
              state: "running",
            },
          ],
          obligations: [{ description: "Prepare the old split.", key: "prep", revision: 1 }],
          revision: 1,
        },
      },
      {
        createdAt: new Date(at.getTime() + 1000),
        id: 2,
        kind: "plan_updated",
        payload: {
          assignments: [
            {
              agent_id: "data-agent",
              key: "prepare",
              obligation_ids: [{ key: "prep", revision: 2 }],
              revision: 2,
              state: "delivered",
            },
            {
              agent_id: "train-agent",
              key: "train",
              obligation_ids: [{ key: "trained", revision: 1 }],
              revision: 1,
              state: "running",
            },
          ],
          obligations: [
            { description: "Prepare Titanic survival data.", key: "prep", revision: 2 },
            { description: "Train a survival model.", key: "trained", revision: 1 },
          ],
          revision: 2,
        },
      },
    ],
    agent: null,
    createdAt: at,
    decisions: [],
    id: "lead",
    name: "Overmind",
    objective: "Prepare and train.",
    parent: null,
    project: "project",
    result: {},
    state: "running",
  };
  const trainer: AgentTaskDetail = {
    ...base,
    actions: [],
    activity: [],
    agent: "train-agent",
    id: "trainer",
    name: "Training",
    objective: "Train a survival model from the prepared data.",
    parent: "lead",
    state: "running",
  };

  render(
    <AgentTaskActivity
      onUpdate={async () => undefined}
      tasks={[{ ...base, result: { participants: [AgentTaskDetailToJSON(trainer)] } }]}
    />
  );

  const plan = document.querySelector("[data-slot='agent-plan']");
  const thread = document.querySelector("[data-slot='agent-activity-thread']");
  expect(plan).toBeTruthy();
  expect(plan?.getAttribute("data-phase")).toBe("running");
  expect(plan?.className).not.toContain("sticky");
  expect(plan?.getAttribute("data-state")).toBe("open");
  expect(thread?.firstElementChild).toBe(plan);
  expect(screen.getByText("1 of 2")).toBeTruthy();
  expect(screen.getByText("Step 2 of 2")).toBeTruthy();
  expect(screen.queryByText("Prepare the old split.")).toBeNull();
  expect(screen.getByText("Prepare Titanic survival data.")).toBeTruthy();
  expect(screen.getByText(/Train a survival model\./)).toBeTruthy();
  expect(plan?.querySelector("[data-status='done']")).toBeTruthy();
  expect(plan?.querySelector("[data-status='active']")?.textContent).toContain("Training");
  expect(document.querySelector("[data-slot='delegation-handoff']")).toBeNull();
  expect(document.querySelectorAll("[data-slot='agent-turn']").length).toBeGreaterThan(0);
  fireEvent.click(screen.getByRole("button", { name: "Collapse plan" }));
  expect(plan?.getAttribute("data-state")).toBe("closed");
  expect(screen.queryByText("Step 2 of 2")).toBeNull();
  expect(screen.getByText("1 of 2")).toBeTruthy();
});

it("links the dataset a query is reading", () => {
  const at = new Date("2026-12-15T12:00:00Z");
  const task: AgentTaskDetail = {
    actions: [
      {
        createdAt: at,
        id: "graph",
        operation: "resolve_resource",
        result: {
          nodes: [
            {
              label: "Titanic-Dataset",
              reference: "dataset:04cfdffc-1c73-4657-972a-14885df881b0",
            },
            {
              label: "Drop duplicate users",
              reference: "cell:99af1d13-38e3-4857-8e8b-1143c7202f9e",
            },
            { label: "Old run", reference: "training_run:543df536-21ef-4487-9cac-57f414c17b69" },
          ],
        },
        state: "succeeded",
      },
      {
        createdAt: new Date(at.getTime() + 1000),
        id: "query",
        operation: "query_dataset_version",
        result: { cell: "99af1d13-38e3-4857-8e8b-1143c7202f9e", rows: [{ survived: 1 }] },
        state: "succeeded",
      },
    ],
    activity: [],
    agent: "data-agent",
    createdAt: at,
    decisions: [],
    id: "data",
    name: "Data",
    objective: "Read the Titanic rows.",
    parent: null,
    project: "project",
    result: {},
    state: "running",
  };

  render(<AgentTaskActivity onUpdate={async () => undefined} tasks={[task]} />);

  expect(screen.getByRole("button", { name: "Titanic-Dataset" })).toBeTruthy();
  expect(screen.queryByRole("button", { name: "Old run" })).toBeNull();
  expect(screen.queryByText("Kind")).toBeNull();
  expect(screen.queryByText("Total")).toBeNull();
});

it("shows every obligation in the current plan snapshot", () => {
  const at = new Date("2026-12-15T16:28:09Z");
  const task: AgentTaskDetail = {
    actions: [],
    activity: [
      {
        createdAt: at,
        id: 19648,
        kind: "plan_updated",
        payload: {
          assignments: [
            {
              agent_id: "data-agent",
              brief: "Prepare the Titanic table.",
              key: "prepare_titanic",
              obligation_ids: [
                { key: "titanic_prepared", revision: 1 },
                { key: "titanic_data_manifest", revision: 1 },
              ],
              revision: 1,
              state: "delivered",
            },
            {
              agent_id: "train-agent",
              brief: "Train the survival model.",
              key: "train_titanic",
              obligation_ids: [{ key: "titanic_trained", revision: 1 }],
              revision: 4,
              state: "waiting",
            },
            {
              agent_id: "bench-agent",
              brief: "Benchmark the checkpoint.",
              key: "benchmark_titanic",
              obligation_ids: [
                { key: "titanic_benchmarked", revision: 1 },
                { key: "titanic_benchmark_report", revision: 1 },
              ],
              revision: 3,
              state: "superseded",
            },
          ],
          obligations: [
            {
              description: "Prepare usable Titanic survival data.",
              key: "titanic_prepared",
              operation: "prepare_dataset",
              revision: 1,
            },
            {
              description: "Retain the preparation manifest.",
              key: "titanic_data_manifest",
              operation: "execute_workspace",
              revision: 1,
            },
            {
              description: "Train the Titanic survival model.",
              key: "titanic_trained",
              operation: "train_model",
              revision: 1,
            },
            {
              description: "Benchmark the trained checkpoint.",
              key: "titanic_benchmarked",
              operation: "benchmark_checkpoint",
              revision: 1,
            },
            {
              description: "Retain the benchmark report.",
              key: "titanic_benchmark_report",
              operation: "execute_workspace",
              revision: 1,
            },
          ],
          revision: 14,
        },
      },
    ],
    agent: null,
    createdAt: at,
    decisions: [],
    id: "lead",
    name: "Overmind",
    objective: "Prepare it, train a model, and benchmark that model.",
    parent: null,
    project: "project",
    result: {},
    state: "failed",
  };

  render(<AgentTaskActivity onUpdate={async () => undefined} tasks={[task]} />);

  const plan = document.querySelector("[data-slot='agent-plan']");
  expect(plan?.getAttribute("data-phase")).toBe("stopped");
  expect(plan?.textContent).toContain("2 of 5");
  expect(screen.getByText("Prepare usable Titanic survival data.")).toBeTruthy();
  expect(screen.getByText("Retain the preparation manifest.")).toBeTruthy();
  expect(screen.getByText("Train the Titanic survival model.")).toBeTruthy();
  expect(screen.getByText("Benchmark the trained checkpoint.")).toBeTruthy();
  expect(screen.getByText("Retain the benchmark report.")).toBeTruthy();
  expect(screen.queryByText("Drafting the plan…")).toBeNull();
});

it("shows a drafting plan before any steps exist", () => {
  const at = new Date("2026-12-15T12:00:00Z");
  const task: AgentTaskDetail = {
    actions: [
      {
        createdAt: at,
        id: "read",
        operation: "read_project_records",
        result: { total: 1 },
        state: "succeeded",
      },
    ],
    activity: [],
    agent: null,
    createdAt: at,
    decisions: [],
    id: "lead",
    name: "Overmind",
    objective: "Prepare Titanic survival data.",
    parent: null,
    project: "project",
    result: {},
    state: "running",
  };
  render(<AgentTaskActivity onUpdate={async () => undefined} tasks={[task]} />);
  const plan = document.querySelector("[data-slot='agent-plan']");
  expect(plan?.getAttribute("data-phase")).toBe("drafting");
  expect(screen.getByText("Drafting the plan…")).toBeTruthy();
  expect(screen.getByText("0 steps")).toBeTruthy();
  expect(plan?.textContent).toContain("Prepare Titanic survival data.");
});

it("marks the plan finished when every step is done", () => {
  const at = new Date("2026-12-15T12:00:00Z");
  const task: AgentTaskDetail = {
    actions: [
      {
        createdAt: at,
        id: "read",
        operation: "read_project_records",
        result: { total: 1 },
        state: "succeeded",
      },
    ],
    activity: [
      {
        createdAt: at,
        id: 1,
        kind: "plan_updated",
        payload: {
          assignments: [
            {
              agent_id: "data-agent",
              key: "prepare",
              obligation_ids: [{ key: "prep", revision: 1 }],
              revision: 1,
              state: "delivered",
            },
          ],
          obligations: [
            { description: "Prepare Titanic survival data.", key: "prep", revision: 1 },
          ],
          revision: 1,
        },
      },
    ],
    agent: null,
    createdAt: at,
    decisions: [],
    id: "lead",
    name: "Overmind",
    objective: "Prepare and train.",
    parent: null,
    project: "project",
    result: {},
    state: "succeeded",
  };
  render(<AgentTaskActivity onUpdate={async () => undefined} tasks={[task]} />);
  const plan = document.querySelector("[data-slot='agent-plan']");
  expect(plan?.getAttribute("data-phase")).toBe("finished");
  expect(screen.getByText("1 of 1")).toBeTruthy();
  expect(screen.getByText("Finished 1 step")).toBeTruthy();
  expect(screen.queryByText(/^Step /)).toBeNull();
});

it("shows the active step on a closed live agent", () => {
  const at = new Date("2026-12-15T12:00:00Z");
  const task: AgentTaskDetail = {
    actions: [
      {
        createdAt: at,
        id: "workspace",
        operation: "execute_workspace",
        result: { summary: "Checking the pinned table" },
        state: "running",
      },
    ],
    activity: [],
    agent: "data",
    createdAt: at,
    decisions: [],
    id: "data",
    name: "Data",
    objective: "Prepare the split.",
    parent: null,
    project: "project",
    result: {},
    state: "running",
  };
  render(<AgentTaskActivity onUpdate={async () => undefined} tasks={[task]} />);
  fireEvent.click(screen.getByRole("button", { name: "Data" }));
  const section = document.querySelector("[data-slot='thinking-state']");
  expect(section?.getAttribute("data-state")).toBe("closed");
  expect(document.querySelector("[data-slot='thinking-state-header']")?.textContent).toContain(
    "Execute workspace"
  );
});

it("renders a reference as a chip that opens a console tab", () => {
  const dataset = "04cfdffc-1c73-4657-972a-14885df881b0";
  const at = new Date("2026-12-15T12:00:00Z");
  const trainer: AgentTaskDetail = {
    actions: [],
    activity: [],
    agent: "train-agent",
    createdAt: new Date(at.getTime() + 1000),
    decisions: [],
    id: "trainer",
    name: "Training",
    objective: `Train dataset:${dataset}, Titanic-Dataset.`,
    parent: "lead",
    project: "project",
    result: {},
    state: "running",
  };
  const lead: AgentTaskDetail = {
    actions: [
      {
        createdAt: at,
        id: "read",
        operation: "read_project_records",
        result: { summary: "Queued training_run:11111111-1111-1111-1111-111111111111." },
        state: "succeeded",
      },
    ],
    activity: [
      {
        createdAt: at,
        id: 1,
        kind: "note",
        payload: { note: `Read dataset:${dataset}, Titanic-Dataset before training.` },
      },
      {
        createdAt: new Date(at.getTime() + 500),
        id: 2,
        kind: "plan_updated",
        payload: {
          assignments: [
            {
              agent_id: "train-agent",
              key: "train",
              obligation_ids: [{ key: "trained", revision: 1 }],
              revision: 1,
              state: "running",
            },
          ],
          obligations: [
            {
              description: `Prepare dataset:${dataset}, Titanic-Dataset.`,
              key: "trained",
              revision: 1,
            },
          ],
          revision: 1,
        },
      },
    ],
    agent: null,
    createdAt: at,
    decisions: [],
    id: "lead",
    name: "Overmind",
    objective: `Prepare dataset:${dataset}, Titanic-Dataset.`,
    parent: null,
    project: "project",
    result: { participants: [AgentTaskDetailToJSON(trainer)] },
    state: "running",
  };

  navigate.mockClear();
  render(<AgentTaskActivity onUpdate={async () => undefined} tasks={[lead]} />);

  const thread = document.querySelector("[data-slot='agent-activity-thread']");
  expect(thread?.textContent).not.toContain(dataset);
  expect(thread?.textContent).not.toContain("11111111-1111-1111-1111-111111111111");
  const chip = screen.getAllByRole("button", { name: "Titanic-Dataset" })[0];
  expect(chip).toBeTruthy();
  fireEvent.click(chip);
  const destination = navigate.mock.calls.at(-1)?.[0] as {
    search?: { workspaceTab?: string };
    to?: string;
  };
  expect(destination.to).toBe(`/datasets/${dataset}`);
  expect(destination.search?.workspaceTab).toMatch(/^\/datasets:/);
  fireEvent.click(screen.getByRole("button", { name: "Training run" }));
  const job = navigate.mock.calls.at(-1)?.[0] as {
    search?: { workspaceTab?: string };
    to?: string;
  };
  expect(job.to).toBe("/training");
  expect(job.search?.workspaceTab).toMatch(/^\/training:/);
});

it("follows workspace output, then keeps the files and the failed handoff after the run stops", () => {
  const createdAt = new Date();
  const plan = {
    inputs: [{ path: "bundle.zip" }],
    outputs: [{ name: "metrics", path: "metrics.json" }],
    title: "Score the frozen classifier",
  };
  const progress = { output: "Reading holdout", state: "accepted" };
  const action = {
    createdAt,
    id: "score",
    operation: "execute_workspace",
    result: {
      native_execution: { stage: "submitting", state: "running" },
      plan,
      progress,
      source_code: "print(42)",
    },
    state: "running",
  };
  const task: AgentTaskDetail = {
    actions: [action],
    activity: [],
    agent: null,
    createdAt,
    decisions: [],
    id: "root",
    modelCallLimit: 10,
    name: "Overmind",
    objective: "Evaluate the model",
    parent: null,
    project: "project",
    result: { usage: { call_budget_consumed: 9, tool_calls: 8 } },
    state: "running",
  };
  const view = (detail: AgentTaskDetail) => (
    <AgentTaskActivity onUpdate={async () => undefined} showResult={false} tasks={[detail]} />
  );
  const stopped = { ...task, actions: [], state: "failed" };
  expect(hasLiveWork({ ...stopped, result: { participants: [AgentTaskDetailToJSON(task)] } })).toBe(
    true
  );
  expect(hasLiveWork(stopped)).toBe(false);
  const { rerender } = render(view(task));
  expect(
    screen.getByRole("progressbar", { name: "Workspace stage" }).getAttribute("aria-valuetext")
  ).toBe("Submitting code");
  expect(screen.getByRole("region", { name: "Workspace code" }).textContent).toContain("print(42)");
  expect(screen.getByText("Reading holdout")).toBeTruthy();
  expect(screen.getByText("bundle.zip")).toBeTruthy();
  expect(screen.queryByText(/saved/i)).toBeNull();
  rerender(
    view({
      ...task,
      actions: [
        {
          ...action,
          result: {
            artifacts: [{ name: "metrics", size: 381 }],
            execution: {
              output: JSON.stringify({
                content: { name: "stdout", text: "Scored 33 rows" },
                type: "stream",
              }),
              state: "completed",
            },
            plan,
            progress,
            state: "completed",
          },
          state: "succeeded",
        },
      ],
      activity: [
        {
          createdAt,
          id: 2,
          kind: "acceptance_recorded",
          payload: {
            request: { cause: "recovery:producer:action", obligation_key: "training_partition" },
            result: { status: "accepted" },
          },
        },
        {
          createdAt,
          id: 1,
          kind: "acceptance_recorded",
          payload: {
            request: { obligation_key: "evaluation_report" },
            result: {
              reasons: [{ code: "wrong_producer", detail: "Use the producing assignment" }],
              status: "unavailable",
            },
          },
        },
      ],
      result: {
        open_obligations: ["evaluation_report"],
        reason: "step_limit",
        usage: {
          call_budget_consumed: 10,
          decisions_by_agent: [
            { agent: null, calls: 3, name: "Overmind" },
            { agent: "data", calls: 7, name: "Data" },
          ],
          tool_calls: 11,
        },
      },
      state: "failed",
    })
  );
  expect(screen.getByText(/evaluation report/i)).toBeTruthy();
  expect(screen.getByText(/metrics.json/)).toBeTruthy();
  expect(screen.getByText(/10 \/ 10 model calls/i)).toBeTruthy();
  expect(screen.getByText("Data · 7 calls")).toBeTruthy();
  expect(document.querySelector("[data-slot=agent-turn][data-state=live]")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Overmind" }));
  fireEvent.click(screen.getByRole("button", { name: /workspace output/i }));
  expect(screen.getByText(/Recovered verified output · training partition/)).toBeTruthy();
  expect(screen.getByText("Scored 33 rows")).toBeTruthy();
  expect(screen.queryByText("Reading holdout")).toBeNull();
  expect(document.querySelector("[data-slot=thinking-state-step][data-status=active]")).toBeNull();
});

it("shows a pinned cell once, compares reported changes and opens its exact version", () => {
  const client = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity } } });
  const cell = {
    cell: "version",
    dataset: "source",
    dataset_name: "Passengers",
    title: "Cleaned fares",
  };
  client.setQueryData(
    ["datasets", "source", "rows", "version", { diff: true, limit: 5, offset: 0 }],
    {
      columns: [{ name: "source_row" }, { name: "fare" }],
      limit: 5,
      marks: { "7": { before: { fare: 19 } } },
      offset: 0,
      rows: [{ _index: 0, fare: 21, source_row: 7 }],
      total: 1,
    }
  );
  const task: AgentTaskDetail = {
    actions: [
      {
        createdAt: new Date(),
        id: "read",
        operation: "query_dataset_version",
        result: { cell: "version" },
        state: "succeeded",
      },
    ],
    activity: [],
    agent: null,
    createdAt: new Date(),
    decisions: [],
    id: "lead",
    name: "Agent",
    objective: "Prepare fares",
    parent: null,
    project: "project",
    result: {
      data_cells: [
        { ...cell, produced: true },
        { ...cell, training_input: true },
      ],
    },
    state: "succeeded",
  };
  render(
    <QueryClientProvider client={client}>
      <AgentTaskActivity onUpdate={async () => undefined} showResult={false} tasks={[task]} />
    </QueryClientProvider>
  );
  expect(screen.getByText(/Output cell · Training input · Cleaned fares/)).toBeTruthy();
  expect(screen.getByRole("cell", { name: "21" })).toBeTruthy();
  expect(screen.queryByText("source_row")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: /review changes/i }));
  expect(screen.getByText(/fare = 19/)).toBeTruthy();
  expect(screen.getByText(/fare = 21/)).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: /Cleaned fares/ }));
  expect(navigate.mock.calls.at(-1)?.[0].search.cell).toBe("version");
});

it("keeps a running evaluation visible after the agent stops and opens the recorded run", () => {
  const client = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity } } });
  const id = "16b66478-795c-488c-bf23-7f662a5b8cd7";
  client.setQueryData(["eval-run", id], {
    name: "Holdout",
    progress: { done: 12, phase: "scoring", rows: 50 },
    status: "running",
  });
  const task: AgentTaskDetail = {
    actions: [
      {
        createdAt: new Date(),
        id: "score",
        operation: "evaluate",
        result: { runs: [{ id, state: "running" }] },
        state: "running",
      },
    ],
    activity: [],
    agent: null,
    createdAt: new Date(),
    decisions: [],
    id: "lead",
    name: "Agent",
    objective: "Evaluate",
    parent: null,
    project: "project",
    result: {},
    state: "failed",
  };
  render(
    <QueryClientProvider client={client}>
      <AgentTaskActivity onUpdate={async () => undefined} showResult={false} tasks={[task]} />
    </QueryClientProvider>
  );
  expect(
    screen.getByRole("progressbar", { name: "Scoring 12/50" }).getAttribute("aria-valuenow")
  ).toBe("24");
  fireEvent.click(screen.getByRole("button", { name: /open evaluation run/i }));
  expect(navigate.mock.calls.at(-1)?.[0].to).toBe(`/evaluations/runs/${id}`);
});

it("compares only revisions of the same transformation on the same input", () => {
  const actions = [
    ["source", "x = 1"],
    ["other", "x = 9"],
    ["source", "x = 2"],
  ].map(([source, python], index) => ({
    createdAt: new Date(index),
    id: String(index),
    operation: "prepare_dataset",
    result: { plan: { name: "Fill missing values", python, source } },
    state: "succeeded",
  }));
  const task: AgentTaskDetail = {
    actions,
    activity: [],
    agent: null,
    createdAt: new Date(),
    decisions: [],
    id: "lead",
    name: "Agent",
    objective: "Prepare",
    parent: null,
    project: "project",
    result: {},
    state: "succeeded",
  };
  render(<AgentTaskActivity onUpdate={async () => undefined} showResult={false} tasks={[task]} />);
  fireEvent.click(screen.getByRole("button", { name: /transform.py/ }));
  expect(screen.getByText(/x = 1/)).toBeTruthy();
  expect(screen.getByText(/x = 2/)).toBeTruthy();
  expect(screen.queryByText(/x = 9/)).toBeNull();
});
