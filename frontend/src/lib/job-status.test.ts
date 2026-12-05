// covers: console-logic
import { expect, it } from "vitest";

import { resolveStatus } from "./job-status";

it("treats in-progress flow stages as running, not as a confirmation prompt", () => {
  expect(resolveStatus("waiting", "unknown").label).toBe("Running");
  expect(resolveStatus("accepted", "unknown").label).toBe("Running");
  expect(resolveStatus("unknown", "queued").label).toBe("Awaiting confirmation");
  expect(resolveStatus("not-a-status", "unknown").label).toBe("Awaiting confirmation");
});
