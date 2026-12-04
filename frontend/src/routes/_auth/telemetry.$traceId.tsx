import { createFileRoute, redirect } from "@tanstack/react-router";

export const Route = createFileRoute("/_auth/telemetry/$traceId")({
  beforeLoad: ({ params, search }) => {
    throw redirect({
      params: { traceId: params.traceId },
      replace: true,
      search: { projectId: search.projectId },
      to: "/observability/$traceId",
    });
  },
  component: () => null,
  validateSearch: (search: Record<string, unknown>) => ({
    projectId: typeof search.projectId === "string" ? search.projectId : undefined,
  }),
});
