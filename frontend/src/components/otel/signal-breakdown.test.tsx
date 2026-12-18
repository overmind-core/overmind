// @vitest-environment jsdom
// covers: console-logic

import { useState } from "react";

import { create } from "@bufbuild/protobuf";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { type SignalInsight, SignalInsightSchema } from "@/lib/otel-rpc/gen/v1/signals_pb";
import { SignalBreakdown } from "./signal-breakdown";
import { SignalsTimePicker } from "./signals-time-picker";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

function Chart({ insights }: { insights: SignalInsight[] }) {
  const [selectedType, setSelectedType] = useState<string | null>(null);
  return (
    <SignalBreakdown
      days={30}
      insights={insights}
      loading={false}
      onRetry={() => {}}
      onSelect={(type) => setSelectedType((current) => (current === type ? null : type))}
      selectedType={selectedType}
    />
  );
}

it("fits count-ordered chips on one row and expands the rest only on click", () => {
  vi.stubGlobal("matchMedia", () => ({ matches: true }));
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe() {}
      disconnect() {}
    }
  );
  vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockImplementation(function (
    this: HTMLElement
  ) {
    return this.dataset.slot === "signal-chip-area" ? 360 : 0;
  });
  vi.spyOn(HTMLElement.prototype, "offsetWidth", "get").mockImplementation(function (
    this: HTMLElement
  ) {
    return this.textContent?.startsWith("+") ? 40 : 100;
  });
  const insights = Array.from({ length: 12 }, (_, index) =>
    create(SignalInsightSchema, {
      dailyCounts: [{ count: BigInt(12 - index), date: "2026-12-04" }],
      signalType: `signal-${String(index).padStart(2, "0")}`,
      title: `Signal ${index + 1}`,
      totalCount: BigInt(12 - index),
    })
  );
  const { container } = render(<Chart insights={insights} />);
  const more = screen.getByRole("button", { name: "Show 9 more signals" });
  expect(screen.getAllByRole("button", { name: /^Signal / })).toHaveLength(3);
  expect(screen.queryByRole("button", { name: /^Signal 6/ })).toBeNull();
  fireEvent.pointerEnter(more);
  fireEvent.focus(more);
  expect(more.getAttribute("aria-expanded")).toBe("false");
  expect(screen.queryByRole("button", { name: /^Signal 6/ })).toBeNull();
  fireEvent.click(more);
  const chips = Array.from(container.querySelectorAll('[data-slot="spend-breakdown-chip"]'));
  expect(chips).toHaveLength(12);
  const colors = chips.map(
    (chip) => (chip.firstElementChild?.firstElementChild as HTMLElement).style.backgroundColor
  );
  expect(new Set(colors).size).toBe(12);
  fireEvent.click(screen.getByRole("button", { name: /^Signal 6/ }));
  expect(screen.getByRole("status").textContent).toContain("7 signal events");
  fireEvent.click(screen.getByRole("button", { name: "Show fewer signals" }));
  expect(screen.queryByRole("button", { name: /^Signal 6/ })).toBeNull();
  expect(screen.getByRole("status").textContent).toContain("78 signal events");
  expect(screen.getByRole("button", { name: "Show 9 more signals" })).toBeTruthy();
});

it("clicking a selected chip again restores the all-signals chart", () => {
  vi.stubGlobal("matchMedia", () => ({ matches: true }));
  const insights = [
    create(SignalInsightSchema, {
      dailyCounts: [
        { count: 3n, date: "2026-12-03" },
        { count: 5n, date: "2026-12-04" },
      ],
      signalType: "slow",
      title: "Slow execution",
      totalCount: 8n,
    }),
    create(SignalInsightSchema, {
      dailyCounts: [
        { count: 2n, date: "2026-12-03" },
        { count: 0n, date: "2026-12-04" },
      ],
      signalType: "loop",
      title: "Repeated calls",
      totalCount: 2n,
    }),
  ];
  const { container } = render(<Chart insights={insights} />);
  const row = screen.getByRole("button", { name: /Slow execution/ });
  const segments = () => container.querySelectorAll('[data-slot="signal-bar-segment"]');
  expect(screen.getByRole("status").textContent).toContain("10 signal events");
  expect(segments()).toHaveLength(4);
  const countSection = row.lastElementChild;
  expect(countSection?.textContent).toBe("8");
  expect(countSection?.classList.contains("border-l")).toBe(true);
  fireEvent.click(row);
  expect(row.getAttribute("aria-pressed")).toBe("true");
  expect(screen.getByRole("status").textContent).toContain("8 signal events");
  expect(segments()).toHaveLength(2);
  const chart = screen.getByRole("group", { name: /Signals by day/ });
  fireEvent.keyDown(chart, { key: "ArrowRight" });
  expect(screen.getByRole("status").textContent).toContain("3 signal events");
  fireEvent.keyDown(chart, { key: "ArrowRight" });
  expect(screen.getByRole("status").textContent).toContain("5 signal events");
  fireEvent.keyDown(chart, { key: "Escape" });
  fireEvent.click(row);
  expect(row.getAttribute("aria-pressed")).toBe("false");
  expect(screen.getByRole("status").textContent).toContain("10 signal events");
  expect(segments()).toHaveLength(4);
});

it("reports unavailable signals without presenting a zero total and allows retry", () => {
  const retry = vi.fn();
  render(
    <SignalBreakdown
      days={30}
      error="Signals unavailable"
      insights={[]}
      loading={false}
      onRetry={retry}
    />
  );
  expect(screen.getByRole("alert").textContent).toContain("Signals unavailable");
  expect(screen.queryByRole("status")).toBeNull();
  expect(screen.queryByText("No signals in this period.")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Retry signals" }));
  expect(retry).toHaveBeenCalledOnce();
});

it("keeps the time range available for empty periods and changes the selected range", () => {
  function EmptyChart() {
    const [days, setDays] = useState<7 | 14 | 30>(30);
    return (
      <SignalBreakdown
        days={days}
        insights={[]}
        loading={false}
        onDaysChange={setDays}
        onRetry={() => {}}
      />
    );
  }
  render(<EmptyChart />);
  expect(screen.getByRole("button", { name: "Last 30 days" }).getAttribute("aria-pressed")).toBe(
    "true"
  );
  fireEvent.click(screen.getByRole("button", { name: "Last 7 days" }));
  expect(screen.getByRole("button", { name: "Last 7 days" }).getAttribute("aria-pressed")).toBe(
    "true"
  );
  expect(screen.getByRole("button", { name: "Last 30 days" }).getAttribute("aria-pressed")).toBe(
    "false"
  );
  expect(screen.getByText("No signals in this period.")).toBeTruthy();
});

it("applies custom dates and prevents reversed ranges", () => {
  vi.spyOn(Date, "now").mockReturnValue(Date.parse("2026-12-06T12:00:00Z"));
  const onRangeChange = vi.fn();
  render(<SignalsTimePicker days={30} onDaysChange={() => {}} onRangeChange={onRangeChange} />);
  fireEvent.click(screen.getByRole("button", { name: "Signals time picker" }));
  fireEvent.input(screen.getByLabelText("Signals from date"), { target: { value: "2026-12-04" } });
  fireEvent.input(screen.getByLabelText("Signals to date"), { target: { value: "2026-12-01" } });
  expect((screen.getByRole("button", { name: "Apply range" }) as HTMLButtonElement).disabled).toBe(
    true
  );
  fireEvent.input(screen.getByLabelText("Signals from date"), { target: { value: "2026-12-01" } });
  fireEvent.input(screen.getByLabelText("Signals to date"), { target: { value: "2026-12-04" } });
  fireEvent.click(screen.getByRole("button", { name: "Apply range" }));
  expect(onRangeChange).toHaveBeenCalledWith("2026-12-01", "2026-12-04");
});

it("opens investigations on the signal day and leaves other columns unmarked", () => {
  vi.stubGlobal("matchMedia", () => ({ matches: true }));
  const select = vi.fn();
  render(
    <SignalBreakdown
      activityDays={{ "2026-12-04": 2 }}
      days={7}
      insights={[
        create(SignalInsightSchema, {
          dailyCounts: [
            { count: 1n, date: "2026-12-03" },
            { count: 2n, date: "2026-12-04" },
          ],
          signalType: "tool_errors",
          title: "Tool errors",
          totalCount: 3n,
        }),
      ]}
      loading={false}
      onActivityDay={select}
      onRetry={() => {}}
    />
  );
  fireEvent.click(screen.getByRole("button", { name: /Show investigations/ }));
  expect(select).toHaveBeenCalledWith("2026-12-04");
});
