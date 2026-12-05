import { createFileRoute, redirect } from "@tanstack/react-router";

export const Route = createFileRoute("/_auth/")({
  beforeLoad: ({ search }) => {
    if (search.experiment)
      throw redirect({
        params: { experimentId: search.experiment },
        replace: true,
        search: { projectId: search.projectId, workspaceTab: `/experiments:${search.experiment}` },
        to: "/experiments/$experimentId",
      });
  },
  component: () => null,
});
