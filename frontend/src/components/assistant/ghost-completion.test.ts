// covers: console-logic
import { describe, expect, it } from "vitest";

import { completionFor } from "./ghost-completion";

const suggestions = ["Summarize progress and flag anything that needs my input."];

describe("completionFor", () => {
  it("offers the first suggestion whole for an empty draft", () => {
    expect(completionFor("", suggestions)).toBe(suggestions[0]);
  });

  it("completes a draft that starts a suggestion, whatever its case", () => {
    expect(completionFor("summ", suggestions)).toBe(suggestions[0].slice(4));
  });

  it("offers nothing for a short draft, a mention or a second line", () => {
    expect(completionFor("Su", suggestions)).toBe("");
    expect(completionFor("Summarize @", suggestions)).toBe("");
    expect(completionFor("Summarize\nprogress", suggestions)).toBe("");
  });
});
