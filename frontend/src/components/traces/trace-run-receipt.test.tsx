// @vitest-environment jsdom
// covers: console-logic
import { fireEvent, render, screen } from "@testing-library/react";
import { expect, it } from "vitest";

import type { TraceReceiptCall } from "@/openapi";
import { TraceDataProvider } from "./contexts/TraceDataContext";
import { TraceRunReceipt } from "./trace-run-receipt";

const call = (overrides: Partial<TraceReceiptCall>): TraceReceiptCall => ({
  cacheReadTokens: null,
  cacheWriteTokens: null,
  inputTokens: null,
  model: null,
  name: "call",
  outputTokens: null,
  reasoningTokens: null,
  spanId: "s",
  totalCost: null,
  totalTokens: null,
  ...overrides,
});

it("keeps unreported usage apart from a reported zero", () => {
  const receipt = [
    call({ inputTokens: 100, spanId: "a", totalCost: 0, totalTokens: 100 }),
    call({ spanId: "b", totalTokens: 20 }),
  ];
  render(
    <TraceDataProvider
      value={{
        isLoading: false,
        projectId: "p",
        receipt,
        spans: [],
        traceId: "t",
        usage: { cacheReadTokens: null, model: null, totalCost: 0, totalTokens: 120 },
      }}
    >
      <TraceRunReceipt />
    </TraceDataProvider>
  );
  fireEvent.click(screen.getByRole("button", { name: /Run receipt/ }));
  expect(screen.getByLabelText("Recorded trace cost").textContent).toBe("$0.00");
  expect(screen.getByText("Costs reported for 1 of 2 calls.")).toBeTruthy();
  expect(screen.getAllByText("partial")).toHaveLength(1);
  expect(screen.getAllByText("Not reported")).toHaveLength(1);
});
