// covers: console-logic
import { expect, it } from "vitest";

import { evalRowsPollingInterval } from "./use-evaluations";

it("reduces refresh frequency as full result sets grow and stops on errors", () => {
  const small = evalRowsPollingInterval(
    { state: { data: { count: 10 }, status: "success" } },
    true
  );
  const large = evalRowsPollingInterval(
    { state: { data: { count: 10_000 }, status: "success" } },
    true
  );
  expect(large).toBeGreaterThan(small as number);
  expect(
    evalRowsPollingInterval({ state: { data: { count: 10_000 }, status: "error" } }, true)
  ).toBe(false);
});
