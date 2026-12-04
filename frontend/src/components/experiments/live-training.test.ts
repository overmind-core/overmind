// covers: console-logic
import { expect, it } from "vitest";

import type { TrainingCampaign } from "@/openapi";
import { campaignJob } from "./live-training";

const campaign = (selectedJob: string | null): TrainingCampaign =>
  ({
    selectedJob,
    trials: [
      { index: 1, job: "first" },
      { index: 2, job: "second" },
    ],
  }) as TrainingCampaign;

it("follows the selected run once there is one, else the newest", () => {
  expect(campaignJob(undefined)).toBeUndefined();
  expect(campaignJob(campaign(null))).toBe("second");
  expect(campaignJob(campaign("first"))).toBe("first");
});
