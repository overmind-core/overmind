import { createFileRoute } from "@tanstack/react-router";

import { BotsWorkspace } from "@/components/workspace/bots-workspace";
export const Route = createFileRoute("/_auth/bots/new")({ component: CreateBotPage });
function CreateBotPage() {
  const { projectId } = Route.useSearch();
  return <BotsWorkspace create key={projectId} projectId={projectId} />;
}
