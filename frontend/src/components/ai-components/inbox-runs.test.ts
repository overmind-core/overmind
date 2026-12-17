// @vitest-environment jsdom
// covers: console-logic
import { expect, it } from "vitest";

import { shortHeadline } from "./inbox-runs";

it("uses the signal and service as the inbox headline without exposing payloads", () => {
  expect(
    shortHeadline(
      JSON.stringify({ id: "sig_123", serviceName: "research", signalType: "tool_loop" })
    )
  ).toBe("Tool loop in research");
  expect(shortHeadline('{"payload":"private"}')).toBe("Incoming event");
  expect(shortHeadline("Check quality. Report issues.")).toBe("Check quality.");
});
