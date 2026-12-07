// covers: console-logic
import { describe, expect, it } from "vitest";

import { projectIdFromProjectsDetailPath, projectSwitchPath } from "./use-project-search-sync";

describe("projectSwitchPath", () => {
  it("opens Home when leaving a project-scoped experiment", () => {
    expect(projectSwitchPath("/experiments/old-project-experiment")).toBe("/");
  });

  it("retains the section while leaving entity details behind", () => {
    expect(projectSwitchPath("/datasets/old-project-dataset")).toBe("/datasets");
    expect(projectSwitchPath("/evaluations/runs/old-project-run")).toBe("/evaluations");
    expect(projectSwitchPath("/training")).toBe("/training");
    expect(projectSwitchPath("/")).toBe("/");
  });
});

describe("projectIdFromProjectsDetailPath", () => {
  it("returns the id on a project settings path", () => {
    expect(projectIdFromProjectsDetailPath("/projects/abc")).toBe("abc");
    expect(projectIdFromProjectsDetailPath("/projects/abc/")).toBe("abc");
  });

  it("returns undefined on the projects list", () => {
    expect(projectIdFromProjectsDetailPath("/projects")).toBeUndefined();
    expect(projectIdFromProjectsDetailPath("/projects/")).toBeUndefined();
  });

  it("returns undefined on nested project paths", () => {
    expect(projectIdFromProjectsDetailPath("/projects/abc/members")).toBeUndefined();
  });
});
