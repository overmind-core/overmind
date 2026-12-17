import { createFileRoute, redirect } from "@tanstack/react-router";

export const Route = createFileRoute("/_auth/telemetry/")({
  beforeLoad: ({ search }) => {
    throw redirect({ replace: true, search, to: "/observability" });
  },
  validateSearch: (search: Record<string, unknown>) => ({
    projectId: typeof search.projectId === "string" ? search.projectId : undefined,
  }),
});
