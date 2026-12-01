import { createFileRoute, redirect } from "@tanstack/react-router";
import z from "zod";

import { projectIdSearchSchema } from "@/lib/schemas";

// Home renders in the layout, one kept-alive instance per Home chat (`workspace`).
export const Route = createFileRoute("/_auth/")({
  beforeLoad: ({ search }) => {
    // An earlier link named the experiment on Home; it has its own page now.
    if (search.experiment)
      throw redirect({
        params: { experimentId: search.experiment },
        replace: true,
        search: {
          projectId: search.projectId,
          workspaceTab: `/experiments:${search.experiment}`,
        },
        to: "/experiments/$experimentId",
      });
  },
  component: () => null,
  validateSearch: projectIdSearchSchema.extend({
    experiment: z.string().optional(),
    workspace: z.string().optional(),
  }),
});
