import { createFileRoute, redirect } from "@tanstack/react-router";

export const Route = createFileRoute("/_auth/experiments/$experimentId")({
  beforeLoad: ({ search }) => {
    throw redirect({ replace: true, search: { projectId: search.projectId }, to: "/bots" });
  },
});
