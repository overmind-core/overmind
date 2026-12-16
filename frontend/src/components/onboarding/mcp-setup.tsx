import { CodingAgentIcon } from "@/components/coding-agent-icon";
import { PromptAgentActions } from "@/components/quickstart/prompt-agent-actions";
import { Button } from "@/components/ui/button";
import { config } from "@/config";
import { onboardingPrompt } from "@/lib/mcp-setup";

export function McpSetup({ projectId }: { projectId?: string }) {
  const prompt = onboardingPrompt(
    window.location.origin,
    config.apiUrl,
    projectId ? { projectId } : undefined
  );

  return (
    <div className="space-y-6">
      <p className="text-sm leading-relaxed text-muted-foreground">
        Bring your project context into your coding agent. Inspect traces, prepare training data and
        compare evaluations from your repository.
      </p>
      <div className="flex flex-wrap items-center gap-3">
        <PromptAgentActions defaultAgent="codex" prompt={prompt} quiet />
        <Button asChild size="sm" variant="outline">
          <a
            aria-label="Install plugin in Codex"
            href="codex://plugins/install/overmind?marketplace=overmind"
          >
            <CodingAgentIcon kind="codex" /> Install plugin
          </a>
        </Button>
      </div>
    </div>
  );
}
