import { createFileRoute, redirect } from "@tanstack/react-router";

import { projectIdSearchSchema } from "@/lib/schemas";

// Experiments start from Home, and their history is the sidebar's Experiments list.
export const Route = createFileRoute("/_auth/experiments/")({
  beforeLoad: ({ search }) => {
    throw redirect({ replace: true, search: { projectId: search.projectId }, to: "/" });
  },
  validateSearch: projectIdSearchSchema,
});
