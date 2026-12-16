// @vitest-environment jsdom
// covers: measured-facts
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";

import { TooltipProvider } from "@/components/ui/tooltip";
import { TraceErrorDetailsView } from "./trace-error-details";

afterEach(cleanup);

it("opens the captured message while keeping stack and context expandable", () => {
  render(
    <TooltipProvider>
      <TraceErrorDetailsView
        details={{
          context: { provider: "example" },
          records: [
            {
              message: "Provider timed out",
              source: "exception",
              stacktrace: "at request (client.py:42)",
              type: "TimeoutError",
            },
          ],
          summary: "Request failed",
        }}
      />
    </TooltipProvider>
  );
  expect(screen.getByText("TimeoutError: Provider timed out")).toBeTruthy();
  expect(screen.queryByText("at request (client.py:42)")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Stack trace" }));
  expect(screen.getByText("at request (client.py:42)")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Context" }));
  expect(screen.getByText("example")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Error message" }));
  expect(screen.queryByText("TimeoutError: Provider timed out")).toBeNull();
  expect(screen.getByRole("button", { name: "Copy error details" })).toBeTruthy();
});

it("shows the recorded summary when no exception message was captured", () => {
  render(
    <TooltipProvider>
      <TraceErrorDetailsView
        details={{ context: {}, records: [], summary: "HTTP 503 from provider" }}
      />
    </TooltipProvider>
  );
  expect(screen.getByText("HTTP 503 from provider")).toBeTruthy();
  expect(screen.queryByRole("button", { name: "Stack trace" })).toBeNull();
});
