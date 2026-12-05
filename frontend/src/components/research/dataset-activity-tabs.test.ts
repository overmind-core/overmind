// @vitest-environment jsdom
// covers: console-logic
import { beforeEach, expect, it } from "vitest";

import { acknowledgeLaunchedTab, currentLaunchedTabs } from "@/lib/launched-tabs";
import type { WorkshopMessage } from "@/openapi";
import { openDatasetActivityTabs } from "./dataset-activity-tabs";

beforeEach(() => {
  for (const tab of currentLaunchedTabs()) acknowledgeLaunchedTab(tab.id);
  sessionStorage.clear();
});

it("opens the delegated dataset once, retaining project scope and ignoring historical tasks", () => {
  const message: WorkshopMessage = {
    datasetActivity: { dataset: "dataset", name: "Medical cases", state: "running", task: "task" },
    id: "run:action",
    role: "activity",
    status: "running",
    text: "Data Workshop",
  };
  expect(openDatasetActivityTabs([message], "project", undefined)).toBeUndefined();
  const tab = openDatasetActivityTabs([message], "project", "user")!;
  expect(tab.href).toContain("/datasets/dataset?");
  expect(tab.href).toContain("projectId=project");
  expect(tab.id).toBe("/datasets:dataset");
  expect(openDatasetActivityTabs([message], "project", "user")).toBeUndefined();
  acknowledgeLaunchedTab(tab.id);
  expect(openDatasetActivityTabs([message], "project", "user")).toBeUndefined();
  expect(
    openDatasetActivityTabs(
      [
        {
          ...message,
          datasetActivity: { ...message.datasetActivity!, state: "completed", task: "finished" },
        },
      ],
      "project",
      "user"
    )
  ).toBeUndefined();
  expect(currentLaunchedTabs()).toHaveLength(0);
});
