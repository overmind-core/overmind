import { expect, test } from "bun:test";

import { formatUsd } from "../src/lib/format";

test("a balance that rounds to zero cents prints without a sign", () => {
  expect(formatUsd("-0.001")).toBe("$0.00");
  expect(formatUsd(-0.004)).toBe("$0.00");
  expect(formatUsd("-1.5")).toBe("-$1.50");
  expect(formatUsd(12.345)).toBe("$12.35");
  expect(formatUsd(-12.345)).toBe("-$12.35");
});
