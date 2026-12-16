// @vitest-environment jsdom
// covers: console-logic
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";

import { BillingAmount, formatBillingAmount } from "./billing-amount";

afterEach(cleanup);

it.each([
  "finetuning-job",
  "inference-ft-model",
  "dedicated-inference",
])("shows the recorded USD charge for %s without converting it to credits", (service) => {
  render(<BillingAmount service={service} usd={12.34} />);
  expect(screen.getByText("$12.34")).toBeTruthy();
  expect(screen.queryByLabelText(/credits/)).toBeNull();
});

it.each(["research", "inference", "scoring"])("keeps %s charges in credits", (service) => {
  render(<BillingAmount service={service} usd={12.34} />);
  expect(screen.getByLabelText("1,234 credits")).toBeTruthy();
});

it("retains sub-cent GPU charges", () => {
  expect(formatBillingAmount("inference-ft-model", 0.0000123)).toBe("$0.0000123");
});
