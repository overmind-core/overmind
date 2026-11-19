import { useState } from "react";

import { useQuery } from "@tanstack/react-query";
import { AnimatePresence, motion, useReducedMotion } from "motion/react";

import { trackEvent } from "@/analytics";
import apiClient from "@/client";
import type { ComposerDraft } from "@/components/assistant/assistant-composer";
import { PromptAgentActions } from "@/components/quickstart/prompt-agent-actions";
import { SetupChecklist } from "@/components/quickstart/setup-checklist";
import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Icon } from "@/components/ui/icons";
import { Progress } from "@/components/ui/progress";
import { config } from "@/config";
import { useOnboardingMilestones } from "@/hooks/use-activity";
import { onboardingPrompt } from "@/lib/mcp-setup";

export function HomeQuickstart({
  projectId,
  onPrompt,
}: {
  projectId: string;
  onPrompt?: (draft: ComposerDraft) => void;
}) {
  const graph = useQuery({
    queryFn: () => apiClient.agent.agentRetrieve({ project: projectId }),
    queryKey: ["agent-graph", projectId],
    refetchInterval: 30_000,
  });
  const milestones = useOnboardingMilestones(projectId, "agent");
  const [preview, setPreview] = useState("live");
  const devPreview =
    import.meta.env.DEV || ["localhost", "127.0.0.1"].includes(window.location.hostname);
  const mode = devPreview ? preview : "live";
  const previewInstallation = mode === "onboarding" || mode === "installing";
  const steps = previewInstallation
    ? [
        { completedAt: mode === "installing" ? new Date(0) : null, label: "Install Overmind" },
        { completedAt: mode === "installing" ? new Date(0) : null, label: "Connect project" },
        { completedAt: null, label: "Inspect repository" },
        { completedAt: null, label: "Sync capabilities" },
      ]
    : milestones.data;
  const actualScan =
    graph.data?.repositorySnapshot ||
    graph.data?.lastSyncedAt ||
    (graph.data?.capabilities.length ?? 0) > 0 ||
    milestones.data?.some((step) => step.kind === "repository_synced" && step.completedAt);

  const scanned = mode === "live" ? actualScan : !previewInstallation;
  const reduce = useReducedMotion();

  // An unavailable graph is not evidence that this project needs setup.
  if (!graph.data && !scanned && mode === "live") return null;

  const completed = steps?.filter((step) => step.completedAt).length ?? 0;
  const next = steps?.find((step) => !step.completedAt);
  const lastCompleted = steps?.filter((step) => step.completedAt).at(-1);
  const unavailable = mode === "live" && milestones.isError;
  const prompt = onboardingPrompt(window.location.origin, config.apiUrl, { projectId });
  const status = unavailable
    ? "Installation status unavailable"
    : !steps
      ? "Loading installation status"
      : completed > 0
        ? next
          ? `Next: ${next.label}`
          : "Waiting for repository scan"
        : "Listening for your coding agent";

  return (
    <motion.div layout="size" transition={{ duration: reduce ? 0 : 0.28 }}>
      {devPreview && (
        <div className="mb-2 flex items-center justify-end gap-2">
          {mode !== "live" && (
            <span className="text-xs text-muted-foreground">Preview · project data unchanged</span>
          )}
          <DropdownMenu>
            <DropdownMenuTrigger asChild>
              <Button size="sm" variant="outline">
                Dev preview
                <Icon.chevronDown />
              </Button>
            </DropdownMenuTrigger>
            <DropdownMenuContent align="end">
              {[
                ["live", "Live project"],
                ["onboarding", "Onboarding · waiting"],
                ["installing", "Onboarding · installing"],
                ["0", "Guide · upload dataset"],
                ["1", "Guide · create eval set"],
                ["2", "Guide · train model"],
                ["3", "Guide · deploy to inference"],
                ["4", "Guide · complete"],
              ].map(([value, label]) => (
                <DropdownMenuItem key={value} onSelect={() => setPreview(value)}>
                  {label}
                  {mode === value && <Icon.success className="ml-auto size-3" />}
                </DropdownMenuItem>
              ))}
            </DropdownMenuContent>
          </DropdownMenu>
        </div>
      )}
      <AnimatePresence initial={false} mode="wait">
        <motion.div
          animate={{ opacity: 1, y: 0 }}
          exit={{ opacity: 0, y: reduce ? 0 : -6 }}
          initial={{ opacity: 0, y: reduce ? 0 : 8 }}
          key={scanned ? "guide" : "installation"}
          transition={{ duration: reduce ? 0 : 0.2 }}
        >
          {scanned ? (
            <SetupChecklist
              key={mode}
              onPrompt={onPrompt}
              previewCompleted={mode === "live" ? undefined : Number(mode)}
              projectId={projectId}
            />
          ) : (
            <section
              aria-label="Agent quickstart"
              className="overflow-hidden rounded-md border border-border bg-card p-1.5"
            >
              <div className="flex flex-wrap items-center justify-between gap-2 px-2 py-1.5">
                <a
                  className="inline-flex items-center gap-2 text-xs text-muted-foreground hover:text-foreground"
                  href="/setup.md"
                  rel="noreferrer"
                  target="_blank"
                >
                  <Icon.code className="size-3.5" />
                  setup.md
                </a>
                <PromptAgentActions
                  defaultAgent="codex"
                  onCopied={() => trackEvent("setup_prompt_copied", { project_id: projectId })}
                  onCopyFailed={() =>
                    trackEvent("setup_prompt_copy_failed", { project_id: projectId })
                  }
                  onOpenClicked={(agent) =>
                    trackEvent("setup_prompt_open_clicked", { agent, project_id: projectId })
                  }
                  prompt={prompt}
                  quiet
                />
              </div>
              <pre
                aria-label="Setup prompt"
                className="whitespace-pre-wrap break-words rounded-sm bg-wash-subtle px-3 py-2.5 font-mono text-xs leading-relaxed text-foreground"
              >
                {prompt}
              </pre>
              <div className="mt-1 space-y-2 rounded-sm bg-wash-subtle px-3 py-2.5">
                <div
                  aria-live="polite"
                  className="flex flex-wrap items-center justify-between gap-x-3 gap-y-1 text-xs"
                >
                  <span className="flex items-center gap-2">
                    <span
                      aria-hidden="true"
                      className={
                        unavailable
                          ? "size-1.5 rounded-sm bg-warning"
                          : "size-1.5 rounded-sm bg-primary"
                      }
                    />
                    {status}
                  </span>
                  {!unavailable && !!steps?.length && (
                    <span className="text-muted-foreground">
                      {completed} / {steps.length} stages
                    </span>
                  )}
                </div>
                {!unavailable && !!steps?.length && (
                  <Progress
                    label={`${completed} of ${steps.length} installation stages complete`}
                    percent={(completed / steps.length) * 100}
                  />
                )}
                {lastCompleted && !unavailable && (
                  <p className="text-xs text-muted-foreground">Completed: {lastCompleted.label}</p>
                )}
              </div>
            </section>
          )}
        </motion.div>
      </AnimatePresence>
    </motion.div>
  );
}
