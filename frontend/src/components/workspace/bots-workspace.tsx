import { useNavigate } from "@tanstack/react-router";

import { AgentInbox } from "@/components/ai-components/agent-inbox";
import { ProjectRequiredEmptyState } from "@/components/project-required-empty-state";
import { AgentSetup } from "@/components/research/agent-setup";
import { Button } from "@/components/ui/button";
import { PageHeader } from "@/components/ui/page-header";
import { PageShell } from "@/components/ui/page-shell";

export function BotsWorkspace({
  projectId,
  create = false,
  selectedAgent,
  selectedRun,
}: {
  projectId?: string;
  create?: boolean;
  selectedAgent?: string;
  selectedRun?: string;
}) {
  const navigate = useNavigate();

  if (!projectId) return <ProjectRequiredEmptyState />;

  if (create) {
    return (
      <PageShell
        header={
          <PageHeader
            actions={
              <Button
                onClick={() => void navigate({ search: { projectId }, to: "/bots" })}
                variant="secondary"
              >
                Agent inbox
              </Button>
            }
            title="Create agent"
          />
        }
        variant="full"
      >
        <section
          aria-label="Agent setup canvas"
          className="agent-setup-canvas relative flex min-h-0 flex-1 overflow-auto"
        >
          <div className="relative m-auto flex w-full justify-center px-4 py-10 md:px-8">
            <AgentSetup
              onCreated={(bot) => void navigate({ search: { bot, projectId }, to: "/bots" })}
              projectId={projectId}
            />
          </div>
        </section>
      </PageShell>
    );
  }

  return (
    <PageShell className="gap-0" header={null} variant="full">
      <AgentInbox projectId={projectId} selectedAgent={selectedAgent} selectedRun={selectedRun} />
    </PageShell>
  );
}
