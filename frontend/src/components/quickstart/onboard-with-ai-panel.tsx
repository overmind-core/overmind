import { useState } from "react";

import { newSetupRef, trackEvent } from "@/analytics";
import { PromptAgentActions } from "@/components/quickstart/prompt-agent-actions";
import { config } from "@/config";
import { onboardingPrompt, setupGuideUrl } from "@/lib/mcp-setup";
import { cn } from "@/lib/utils";

export function OnboardWithAiPanel({
  className,
  compact = false,
  datasetId,
  onPromptCopied,
  projectId,
  waitingHint,
}: {
  className?: string;
  compact?: boolean;
  datasetId?: string;
  onPromptCopied?: () => void;
  projectId?: string;
  waitingHint?: string;
}) {
  const [setupRef] = useState(newSetupRef);
  const prompt = onboardingPrompt(
    window.location.origin,
    config.apiUrl,
    projectId ? { datasetId, projectId } : undefined,
    setupRef
  );

  const guide = setupGuideUrl(window.location.origin, setupRef);
  return (
    <div className={cn(compact ? "space-y-2" : "space-y-3", className)}>
      {!compact && (
        <p className="text-xs text-muted-foreground">
          {datasetId
            ? "Open a workspace in your coding agent and paste the prompt. It prepares the uploaded data here; no repository is needed."
            : "Open your repository in your coding agent with the repo root as the workspace folder, then paste the prompt."}{" "}
          Your agent signs in to Overmind through its MCP connection.
        </p>
      )}
      <p
        aria-label={compact ? "Setup prompt" : undefined}
        className={cn(
          "rounded-sm border border-border bg-wash-subtle px-3 py-2 text-sm text-foreground [overflow-wrap:anywhere]",
          !compact && "whitespace-break-spaces rounded-md"
        )}
      >
        {compact ? (
          <>
            {prompt.slice(0, -guide.length).replace(/\s+/g, " ")}
            <a
              className="underline underline-offset-2"
              // Without the ref: a person opening the guide here is not their agent reading it.
              href={setupGuideUrl(window.location.origin)}
              rel="noreferrer"
              target="_blank"
            >
              {guide}
            </a>
          </>
        ) : (
          prompt
        )}
      </p>
      <PromptAgentActions
        onCopied={() => {
          trackEvent("setup_prompt_copied", {
            dataset_id: datasetId,
            project_id: projectId,
            setup_ref: setupRef,
          });
          onPromptCopied?.();
        }}
        onCopyFailed={() =>
          trackEvent("setup_prompt_copy_failed", { dataset_id: datasetId, project_id: projectId })
        }
        onOpenClicked={(agent) =>
          trackEvent("setup_prompt_open_clicked", {
            agent,
            dataset_id: datasetId,
            project_id: projectId,
            setup_ref: setupRef,
          })
        }
        prompt={prompt}
      />
      {waitingHint ? <p className="text-xs text-muted-foreground">{waitingHint}</p> : null}
    </div>
  );
}
