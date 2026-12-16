import { createFileRoute } from "@tanstack/react-router";

import { BotsWorkspace } from "@/components/workspace/bots-workspace";
export const Route = createFileRoute("/_auth/bots/")({ component: BotsPage });
function BotsPage() {
  const { projectId, bot, run } = Route.useSearch();
  return (
    <BotsWorkspace
      key={`${projectId}:${bot ?? "all"}`}
      projectId={projectId}
      selectedAgent={bot}
      selectedRun={run}
    />
  );
}
