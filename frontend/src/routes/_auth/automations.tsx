import { createFileRoute, redirect } from "@tanstack/react-router";

export const Route = createFileRoute("/_auth/automations")({
  beforeLoad: ({ search }) => {
    throw redirect({ replace: true, search: { projectId: search.projectId }, to: "/bots" });
  },
});
