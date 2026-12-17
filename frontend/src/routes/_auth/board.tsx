import { createFileRoute } from "@tanstack/react-router";

import { AgentBoard } from "@/components/ai-components/agent-board";
import { ProjectRequiredEmptyState } from "@/components/project-required-empty-state";

export const Route = createFileRoute("/_auth/board")({ component: BoardPage });

function BoardPage() {
  const { projectId } = Route.useSearch();
  return projectId ? (
    <AgentBoard key={projectId} projectId={projectId} />
  ) : (
    <ProjectRequiredEmptyState />
  );
}
