// @vitest-environment jsdom
// covers: console-logic
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { CreditTopUp } from "./credit-top-up";

vi.mock("@/client", () => ({
  default: {
    billing: {
      billingAccountRetrieve: vi.fn(async () => ({ creditsSpentUsd: "0", creditsUsd: "10" })),
      billingTopupCreate: vi.fn(),
      billingUsageRetrieve: vi.fn(async () => ({ days: 30, records: [] })),
    },
  },
}));
afterEach(cleanup);
it("requires an exact whole-dollar purchase instead of rounding a custom amount", async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <CreditTopUp />
    </QueryClientProvider>
  );
  fireEvent.click(screen.getByRole("button", { name: "Other" }));
  const input = screen.getByRole("spinbutton");
  for (const value of ["", "25.9", "1001", "0"]) {
    fireEvent.change(input, { target: { value } });
    expect(screen.getByRole("button", { name: "Continue" }).hasAttribute("disabled")).toBe(true);
  }
  fireEvent.change(input, { target: { value: "25" } });
  expect(screen.getByRole("button", { name: "Continue" }).hasAttribute("disabled")).toBe(false);
  client.clear();
});
