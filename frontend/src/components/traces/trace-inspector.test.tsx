// @vitest-environment jsdom
// covers: measured-facts
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { TooltipProvider } from "@/components/ui/tooltip";
import type { SpanRow } from "@/hooks/use-traces";
import type { TraceReceiptCall, TraceUsage } from "@/openapi";
import { TraceDataProvider } from "./contexts/TraceDataContext";
import { TraceSelectionProvider } from "./contexts/TraceSelectionContext";
import { buildSpanTree } from "./lib/tree-building";
import { SpanDetailView } from "./SpanDetailView";
import { SpanTree } from "./SpanTree";
import { TracePanelDetail } from "./TracePanelDetail";
import { TracePanelNavigation } from "./TracePanelNavigation";
import { TraceRunReceipt } from "./trace-run-receipt";

const root: SpanRow = {
  capability: null,
  capabilityName: null,
  durationNano: 1000000,
  endTimeUnixNano: 1000000,
  evalMetrics: {},
  evalScore: null,
  events: [],
  inputAttribute: null,
  inputs: null,
  model: null,
  name: "Agent",
  outputAttribute: null,
  outputs: null,
  parentSpanId: null,
  policyOutcome: null,
  scopeName: "agent",
  spanAttributes: {},
  spanId: "root",
  spanType: null,
  startTimeUnixNano: 0,
  statusCode: 1,
  statusMessage: "",
  totalCost: null,
  totalTokens: null,
  traceId: "trace",
  traceScores: {},
  trajectoryScore: null,
};
const child: SpanRow = { ...root, name: "Lookup", parentSpanId: "root", spanId: "child" };
function Fixture({
  children,
  spans = [root, child],
  usage,
  receipt,
  initialSpanId,
}: {
  children: React.ReactNode;
  spans?: SpanRow[];
  usage?: TraceUsage;
  receipt?: TraceReceiptCall[];
  initialSpanId?: string;
}) {
  return (
    <TraceDataProvider
      value={{ isLoading: false, projectId: "project", receipt, spans, traceId: "trace", usage }}
    >
      <TooltipProvider>
        <TraceSelectionProvider initialSpanId={initialSpanId}>{children}</TraceSelectionProvider>
      </TooltipProvider>
    </TraceDataProvider>
  );
}
afterEach(cleanup);

const call: TraceReceiptCall = {
  cacheReadTokens: 50,
  cacheWriteTokens: null,
  inputTokens: 100,
  model: "gpt-4.1",
  name: "Lookup",
  outputTokens: 20,
  reasoningTokens: null,
  spanId: "child",
  totalCost: 0,
  totalTokens: 120,
};

describe("Trace inspector", () => {
  it.each(["Tree", "Waterfall"])("filters %s by chip type across hidden ancestors", (view) => {
    render(
      <Fixture
        spans={[
          { ...root, name: "Tool planner", spanAttributes: { "overmind.span.type": "function" } },
          { ...child, spanType: "tool_call" },
          {
            ...child,
            name: "Reason",
            parentSpanId: "child",
            spanId: "model",
            spanType: "llm_call",
          },
          {
            ...child,
            name: "Execute",
            parentSpanId: "model",
            spanAttributes: { "overmind.span.type": "tool" },
            spanId: "nested",
          },
        ]}
      >
        <TracePanelNavigation />
      </Fixture>
    );
    fireEvent.mouseDown(screen.getByRole("tab", { name: view }), { button: 0 });
    fireEvent.click(screen.getByRole("button", { name: "Collapse Tool planner" }));
    const search = screen.getByRole("searchbox", { name: "Search spans" });
    fireEvent.change(search, { target: { value: " ToOl " } });
    expect(screen.getByText("Lookup")).toBeTruthy();
    expect(screen.getByText("Execute")).toBeTruthy();
    expect(screen.queryByText("Tool planner")).toBeNull();
    expect(screen.queryByText("Reason")).toBeNull();
    expect(screen.getAllByText("Tool")).toHaveLength(2);
    fireEvent.change(search, { target: { value: "model" } });
    expect(screen.getByText("Reason")).toBeTruthy();
    expect(screen.queryByText("Lookup")).toBeNull();
    expect(screen.queryByText("Execute")).toBeNull();
    fireEvent.change(search, { target: { value: "workflow" } });
    expect(screen.getByText("No matching spans")).toBeTruthy();
    fireEvent.change(search, { target: { value: "" } });
    expect(screen.getByText("Tool planner")).toBeTruthy();
    expect(screen.queryByText("Lookup")).toBeNull();
    expect(screen.getByRole("button", { name: "Expand Tool planner" })).toBeTruthy();
  });
  it.each([
    "ambiguous",
    "different assignment",
    "recorded parent",
  ])("preserves recorded ancestry when delegation is %s", (caseName) => {
    const assignment = { ...root, name: "research.assignment" };
    const attrs = {
      "research.action.id": "action-1",
      "research.action.tool": "workshop",
      "research.assignment.id": "assignment-1",
    };
    const action = { ...child, name: "research.action", spanAttributes: attrs };
    const other = {
      ...child,
      name: caseName === "ambiguous" ? "research.action" : "Wrapper",
      spanAttributes: attrs,
      spanId: "other",
    };
    const call = {
      ...child,
      name: "research.workshop.model",
      parentSpanId: caseName === "recorded parent" ? "other" : "root",
      spanAttributes: {
        ...attrs,
        "research.assignment.id":
          caseName === "different assignment" ? "another-assignment" : "assignment-1",
      },
      spanId: "call",
    };
    const tree = buildSpanTree([assignment, action, other, call]);
    const parent =
      caseName === "recorded parent"
        ? tree[0].children.find((node) => node.id === "other")!
        : tree[0];
    expect(parent.children.some((node) => node.id === "call")).toBe(true);
  });

  it.each([
    "Tree",
    "Waterfall",
  ])("groups recorded Workshop delegation calls in %s without rewriting span parents", (view) => {
    const assignment = { ...root, name: "research.assignment" };
    const delegation = {
      ...child,
      name: "research.action",
      spanAttributes: {
        "research.action.id": "action-1",
        "research.action.tool": "workshop",
        "research.assignment.id": "assignment-1",
      },
    };
    const call = {
      ...child,
      name: "research.workshop.model",
      spanAttributes: {
        "research.action.id": "action-1",
        "research.assignment.id": "assignment-1",
      },
      spanId: "call",
      spanType: "llm_call" as const,
    };
    const otherCall = {
      ...call,
      name: "research.workshop.other",
      spanAttributes: { ...call.spanAttributes, "research.action.id": "other-action" },
      spanId: "other",
    };
    render(
      <Fixture initialSpanId="call" spans={[assignment, delegation, call, otherCall]}>
        <TracePanelNavigation />
      </Fixture>
    );
    fireEvent.mouseDown(screen.getByRole("tab", { name: view }), { button: 0 });
    fireEvent.click(screen.getByRole("button", { name: "Collapse research.action" }));
    expect(
      screen.queryByRole("button", { name: /research.workshop.model/, pressed: true })
    ).toBeNull();
    expect(
      screen.getByRole("button", { name: /research.workshop.other/, pressed: false })
    ).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Expand research.action" }));
    expect(
      screen.getByRole("button", { name: /research.workshop.model/, pressed: true })
    ).toBeTruthy();
    expect(call.parentSpanId).toBe("root");
  });

  it("keeps waterfall descendants together and collapses branches without changing selection", () => {
    const sibling = { ...child, name: "Sibling", spanId: "sibling", startTimeUnixNano: 20 };
    const nested = {
      ...child,
      name: "Generate",
      parentSpanId: "child",
      spanId: "nested",
      spanType: "llm_call" as const,
      startTimeUnixNano: 30,
    };
    render(
      <Fixture
        initialSpanId="nested"
        spans={[sibling, nested, { ...child, spanType: "tool_call" }, root]}
      >
        <TracePanelNavigation />
        <TracePanelDetail />
      </Fixture>
    );
    const waterfall = screen.getByRole("region", { name: "Trace waterfall" });
    const selectedRows = () =>
      Array.from(waterfall.querySelectorAll("button[aria-pressed]")).map((row) => row.textContent);
    expect(selectedRows().map((label) => label?.split("—")[0])).toEqual([
      expect.stringContaining("Agent"),
      expect.stringContaining("Lookup"),
      expect.stringContaining("Generate"),
      expect.stringContaining("Sibling"),
    ]);
    expect(within(waterfall).getByText("Model")).toBeTruthy();
    expect(within(waterfall).getByText("Tool")).toBeTruthy();
    fireEvent.click(within(waterfall).getByRole("button", { name: "Collapse Lookup" }));
    expect(within(waterfall).queryByRole("button", { name: /Generate/, pressed: true })).toBeNull();
    expect(within(waterfall).getByRole("button", { name: /Sibling/, pressed: false })).toBeTruthy();
    fireEvent.click(within(waterfall).getByRole("button", { name: "Expand Lookup" }));
    expect(within(waterfall).getByRole("button", { name: /Generate/, pressed: true })).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Collapse all spans" }));
    expect(selectedRows()).toHaveLength(1);
    fireEvent.click(screen.getByRole("button", { name: "Expand all spans" }));
    expect(selectedRows()).toHaveLength(4);
  });

  it("renders retained tool source as code rather than an escaped JSON string", async () => {
    const source = 'import json\n\n# Keep this comment\nprint("<result>", 2 ** 3)\n';
    render(
      <Fixture>
        <SpanDetailView
          span={{
            ...root,
            inputs: [
              {
                role: "assistant",
                tool_calls: [
                  { function: { arguments: JSON.stringify({ code: source }), name: "python" } },
                ],
              },
            ],
          }}
        />
      </Fixture>
    );
    const panel = await screen.findByRole("region", { name: "code" });
    expect(panel.querySelector("code")?.textContent).toBe(source);
    await waitFor(() => expect(panel.querySelector("code span[style]")).not.toBeNull());
    expect(panel.querySelector("code")?.textContent).toBe(source);
    fireEvent.click(within(panel).getByRole("button", { name: "Collapse code" }));
    expect(
      within(panel).getByRole("button", { name: "Expand code" }).getAttribute("aria-expanded")
    ).toBe("false");
    fireEvent.click(within(panel).getByRole("button", { name: "Expand code" }));
    expect(panel.querySelector("code")?.textContent).toBe(source);
  });
  it("uses code panels for fenced output while preserving prose and inline code", async () => {
    render(
      <Fixture>
        <SpanDetailView
          span={{ ...root, inputs: "Run `query`:\n\n```sql\nSELECT * FROM samples;\n```\n\nDone." }}
        />
      </Fixture>
    );
    const panel = await screen.findByRole("region", { name: "sql" });
    expect(panel.querySelector("code")?.textContent).toBe("SELECT * FROM samples;");
    expect(screen.getByText("query").tagName).toBe("CODE");
    expect(screen.getByText("Done.")).toBeTruthy();
  });
  it("copies the entire source even when only the first lines are visible", async () => {
    const source = Array.from({ length: 205 }, (_, index) => `print(${index})`).join("\n");
    const original = Object.getOwnPropertyDescriptor(navigator, "clipboard");
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText } });
    try {
      render(
        <Fixture>
          <SpanDetailView span={{ ...root, inputs: { code: source } }} />
        </Fixture>
      );
      const panel = screen.getByRole("region", { name: "code" });
      expect(panel.querySelector("code")?.textContent).not.toContain("print(204)");
      fireEvent.click(within(panel).getByRole("button", { name: "Copy code" }));
      await waitFor(() => expect(writeText).toHaveBeenCalledWith(source));
      fireEvent.click(within(panel).getByRole("button", { name: "Show all 205 lines" }));
      expect(panel.querySelector("code")?.textContent).toBe(source);
    } finally {
      if (original) Object.defineProperty(navigator, "clipboard", original);
      else Reflect.deleteProperty(navigator, "clipboard");
    }
  });
  it("shows the full run receipt while switching waterfall spans", () => {
    render(
      <Fixture
        receipt={[
          call,
          {
            ...call,
            cacheReadTokens: 0,
            inputTokens: 60,
            name: "Respond",
            spanId: "respond",
            totalTokens: 80,
          },
        ]}
        spans={[
          { ...root, totalTokens: 9000 },
          { ...child, spanType: "llm_call", totalTokens: 120 },
          { ...child, name: "Respond", spanId: "respond", spanType: "llm_call", totalTokens: 80 },
        ]}
        usage={{ cacheReadTokens: 50, model: null, totalCost: 0, totalTokens: 200 }}
      >
        <TracePanelNavigation />
        <TraceRunReceipt />
      </Fixture>
    );
    fireEvent.click(screen.getByRole("button", { name: "Expand Run receipt" }));
    const waterfall = screen.getByRole("region", { name: "Trace waterfall" });
    fireEvent.click(within(waterfall).getByRole("button", { name: /Respond/ }));
    expect(screen.getByText("200 tokens")).toBeTruthy();
    expect(screen.getByText("Cache read").parentElement?.textContent).toContain("50");
    expect(screen.getByLabelText("Recorded trace cost").textContent).toBe("$0.00");
    expect(screen.queryByRole("combobox", { name: "Span usage" })).toBeNull();
    const byModel = screen.getByRole("list", { name: "Usage by model" });
    expect(within(byModel).getAllByRole("listitem")).toHaveLength(1);
    expect(within(byModel).getByText("2 calls")).toBeTruthy();
    expect(within(byModel).getByText("200")).toBeTruthy();
    fireEvent.mouseDown(screen.getByRole("tab", { name: "By call" }), { button: 0 });
    const byCall = screen.getByRole("list", { name: "Usage by call" });
    expect(within(byCall).getAllByRole("listitem")).toHaveLength(2);
    fireEvent.click(within(byCall).getByRole("button", { name: "Expand 2. Respond usage" }));
    const response = within(byCall).getAllByRole("listitem")[1];
    expect(within(response).getByText("Input").parentElement?.textContent).toContain("60");
    expect(screen.getByText("200 tokens")).toBeTruthy();
    expect(screen.getByLabelText("Recorded trace cost").textContent).toBe("$0.00");
  });
  it("labels partially reported usage without turning missing metrics into zeroes", () => {
    render(
      <Fixture
        receipt={[
          call,
          {
            ...call,
            cacheReadTokens: null,
            inputTokens: null,
            outputTokens: null,
            spanId: "unknown",
            totalCost: null,
            totalTokens: null,
          },
        ]}
        usage={{ cacheReadTokens: 50, model: "gpt-4.1", totalCost: 0, totalTokens: 120 }}
      >
        <TraceRunReceipt />
      </Fixture>
    );
    fireEvent.click(screen.getByRole("button", { name: "Expand Run receipt" }));
    expect(screen.getByText("Input").parentElement?.textContent).toContain("100partial");
    expect(screen.getByText("Costs reported for 1 of 2 calls.")).toBeTruthy();
    fireEvent.mouseDown(screen.getByRole("tab", { name: "By call" }), { button: 0 });
    const unknown = within(screen.getByRole("list", { name: "Usage by call" })).getAllByRole(
      "listitem"
    )[1];
    expect(within(unknown).getAllByText("Not reported")).toHaveLength(2);
    expect(within(unknown).queryByText("$0.00")).toBeNull();
    fireEvent.click(within(unknown).getByRole("button"));
    expect(within(unknown).getAllByText("Not reported")).toHaveLength(4);
  });
  it("keeps the receipt available when the run has no reported usage", () => {
    render(
      <Fixture usage={{ cacheReadTokens: null, model: null, totalCost: null, totalTokens: null }}>
        <TraceRunReceipt />
      </Fixture>
    );
    fireEvent.click(screen.getByRole("button", { name: "Expand Run receipt" }));
    expect(screen.getByText("No token usage or cost reported.")).toBeTruthy();
    expect(screen.queryByLabelText("Recorded trace cost")).toBeNull();
  });
  it("distinguishes an unreported cost from a free run", () => {
    render(
      <Fixture usage={{ cacheReadTokens: null, model: null, totalCost: null, totalTokens: 200 }}>
        <TraceRunReceipt />
      </Fixture>
    );
    fireEvent.click(screen.getByRole("button", { name: "Expand Run receipt" }));
    expect(screen.getByText("200 tokens")).toBeTruthy();
    expect(screen.getByText("Cost not reported")).toBeTruthy();
    expect(screen.queryByLabelText("Recorded trace cost")).toBeNull();
  });
  it("opens the failed call in the waterfall and updates the payload when another span is selected", () => {
    render(
      <Fixture
        spans={[
          { ...root, outputs: "Run result" },
          { ...child, inputs: "Failed lookup input", spanType: "tool_call", statusCode: 2 },
        ]}
      >
        <TracePanelNavigation />
        <TracePanelDetail />
      </Fixture>
    );

    const waterfall = screen.getByRole("region", { name: "Trace waterfall" });
    expect(within(waterfall).getByRole("button", { name: /Lookup/, pressed: true })).toBeTruthy();
    expect(screen.getByText("Failed lookup input")).toBeTruthy();

    fireEvent.click(within(waterfall).getByRole("button", { name: /Agent/, pressed: false }));
    expect(screen.getByText("Run result")).toBeTruthy();
    expect(screen.queryByText("Failed lookup input")).toBeNull();
  });
  it("highlights the linked signal span instead of the default failed call", () => {
    render(
      <Fixture
        initialSpanId="root"
        spans={[
          { ...root, outputs: "Linked call output" },
          { ...child, spanType: "tool_call", statusCode: 2 },
        ]}
      >
        <TracePanelNavigation />
        <TracePanelDetail />
      </Fixture>
    );
    const waterfall = screen.getByRole("region", { name: "Trace waterfall" });
    expect(within(waterfall).getByRole("button", { name: /Agent/, pressed: true })).toBeTruthy();
    expect(screen.getByText("Linked call output")).toBeTruthy();
  });
  it.each([
    "Tree",
    "Waterfall",
  ])("resizes %s from the keyboard and keeps the selected span", (view) => {
    render(
      <Fixture>
        <TracePanelNavigation />
      </Fixture>
    );
    fireEvent.mouseDown(screen.getByRole("tab", { name: view }), { button: 0 });
    const handle = screen.getByRole("separator", { name: `Resize ${view.toLowerCase()}` });
    const chart = document.getElementById(handle.getAttribute("aria-controls")!)!;
    const start = Number(handle.getAttribute("aria-valuenow"));
    const selected = within(chart).getByRole("button", { pressed: true });
    fireEvent.keyDown(handle, { key: "ArrowDown" });
    expect(Number(handle.getAttribute("aria-valuenow"))).toBeGreaterThan(start);
    expect(within(chart).getByRole("button", { pressed: true })).toBe(selected);
    fireEvent.keyDown(handle, { key: "End" });
    expect(handle.getAttribute("aria-valuenow")).toBe(handle.getAttribute("aria-valuemax"));
    fireEvent.doubleClick(handle);
    expect(Number(handle.getAttribute("aria-valuenow"))).toBe(start);
  });
  it.each([false, 0, [], ""])("preserves captured payload %j", (value) => {
    render(
      <Fixture>
        <SpanDetailView span={{ ...root, inputs: value, outputs: null }} />
      </Fixture>
    );
    const input = screen.getByRole("tabpanel", { name: "Input" });
    expect(within(input).getByText(value === "" ? '""' : JSON.stringify(value))).toBeTruthy();
    fireEvent.mouseDown(screen.getByRole("tab", { name: "Output" }), { button: 0 });
    expect(screen.getByRole("tabpanel", { name: "Output" }).textContent).toContain("Not captured");
  });
  it("keeps extra payload attributes accessible without duplicating the selected input", () => {
    render(
      <Fixture>
        <SpanDetailView
          span={{
            ...root,
            inputAttribute: "overmind.input",
            inputs: "Rendered input",
            spanAttributes: {
              "gen_ai.input.messages": "Unrendered messages",
              "overmind.input": "Rendered input",
            },
          }}
        />
      </Fixture>
    );
    fireEvent.mouseDown(screen.getByRole("tab", { name: "Attributes" }), { button: 0 });
    expect(screen.getByText("gen_ai.input.messages")).toBeTruthy();
    expect(screen.queryByText("overmind.input")).toBeNull();
  });
  it("renders events whose timestamp is not a valid time", () => {
    render(
      <Fixture>
        <SpanDetailView
          span={{ ...root, events: [{ name: "provider.retry", timeUnixNano: Number.MAX_VALUE }] }}
        />
      </Fixture>
    );
    fireEvent.mouseDown(screen.getByRole("tab", { name: /Events/ }), { button: 0 });
    expect(screen.getByText("provider.retry")).toBeTruthy();
    expect(screen.queryByText("Time")).toBeNull();
  });
  it("shows content-block messages as text, with non-text blocks as JSON", () => {
    const request = {
      messages: [
        {
          content: [
            { text: "Who won?", type: "text" },
            { content: "42", tool_use_id: "t1", type: "tool_result" },
          ],
          role: "user",
        },
      ],
    };
    render(
      <Fixture>
        <SpanDetailView span={{ ...root, inputs: JSON.stringify(request), outputs: null }} />
      </Fixture>
    );
    expect(screen.getByText(/Who won\?/)).toBeTruthy();
    expect(screen.getByText(/"tool_result"/)).toBeTruthy();
  });
  it("shows OTel GenAI messages: text, tool calls and results, not server-tool results", () => {
    const answer = [
      {
        parts: [
          { arguments: { query: "who won" }, id: "t1", name: "web_search", type: "tool_call" },
          { id: "t1", response: [{ title: "Search result" }], type: "tool_call_response" },
          { content: "Team A won.", type: "text" },
        ],
        role: "assistant",
      },
    ];
    const toolResult = [
      { parts: [{ id: "t2", response: "16C, cloudy", type: "tool_call_response" }], role: "user" },
    ];
    render(
      <Fixture>
        <SpanDetailView
          span={{ ...root, inputs: JSON.stringify(toolResult), outputs: JSON.stringify(answer) }}
        />
      </Fixture>
    );
    expect(screen.getByText("16C, cloudy")).toBeTruthy();
    fireEvent.mouseDown(screen.getByRole("tab", { name: "Output" }), { button: 0 });
    expect(screen.getByText("Team A won.")).toBeTruthy();
    expect(screen.getByText("web_search")).toBeTruthy();
    expect(screen.queryByText(/Search result/)).toBeNull();
  });
  it("reveals matching descendants without changing the saved collapsed state", () => {
    const { rerender } = render(
      <Fixture>
        <SpanTree />
      </Fixture>
    );
    fireEvent.click(screen.getByRole("button", { name: "Collapse Agent" }));
    expect(screen.queryByText("Lookup")).toBeNull();
    rerender(
      <Fixture>
        <SpanTree search="Lookup" />
      </Fixture>
    );
    expect(screen.getByText("Lookup")).toBeTruthy();
    expect(screen.getByText("Agent")).toBeTruthy();
    rerender(
      <Fixture>
        <SpanTree />
      </Fixture>
    );
    expect(screen.queryByText("Lookup")).toBeNull();
  });
});
