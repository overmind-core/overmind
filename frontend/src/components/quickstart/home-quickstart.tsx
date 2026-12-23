import { useCallback, useEffect, useState } from "react";

import { useQuery } from "@tanstack/react-query";
import { AnimatePresence, motion, useReducedMotion } from "motion/react";

import { newSetupRef, trackEvent } from "@/analytics";
import apiClient from "@/client";
import type { ComposerDraft } from "@/components/assistant/assistant-composer";
import { PromptAgentActions } from "@/components/quickstart/prompt-agent-actions";
import { SetupChecklist } from "@/components/quickstart/setup-checklist";
import { Icon } from "@/components/ui/icons";
import { Progress } from "@/components/ui/progress";
import { config } from "@/config";
import { useOnboardingMilestones } from "@/hooks/use-activity";
import { usePersistedState } from "@/hooks/use-persisted-state";
import { onboardingPrompt } from "@/lib/mcp-setup";
import { ContextualPrompts } from "./contextual-prompts";

export function HomeQuickstart({
  projectId,
  onPrompt,
}: {
  projectId: string;
  onPrompt?: (draft: ComposerDraft) => void;
}) {
  const [phase, setPhase] = usePersistedState<"scanned" | "complete" | null>(
    `home-setup:${projectId}`,
    null
  );
  const graph = useQuery({
    enabled: !phase,
    queryFn: () => apiClient.agent.agentRetrieve({ project: projectId }),
    queryKey: ["agent-graph", projectId],
    refetchInterval: 30_000,
  });
  const milestones = useOnboardingMilestones(projectId, "agent", !phase);
  const steps = milestones.data;
  const scanned = !!(
    graph.data?.repositorySnapshot ||
    graph.data?.lastSyncedAt ||
    (graph.data?.capabilities.length ?? 0) > 0 ||
    steps?.some((step) => step.kind === "repository_synced" && step.completedAt)
  );
  useEffect(() => {
    if (!phase && scanned) setPhase((current) => current ?? "scanned");
  }, [phase, scanned, setPhase]);
  const completeSetup = useCallback(() => setPhase("complete"), [setPhase]);
  const stage = phase ?? (scanned ? "scanned" : "installation");
  const [setupRef] = useState(newSetupRef);

  const reduce = useReducedMotion();

  // An unavailable graph is not evidence that this project needs setup.
  if (!graph.data && stage === "installation") return null;

  const completed = steps?.filter((step) => step.completedAt).length ?? 0;
  const next = steps?.find((step) => !step.completedAt);
  const lastCompleted = steps?.filter((step) => step.completedAt).at(-1);
  const unavailable = milestones.isError;
  const prompt = onboardingPrompt(window.location.origin, config.apiUrl, { projectId }, setupRef);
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
      <AnimatePresence initial={false} mode="wait">
        <motion.div
          animate={{ opacity: 1, y: 0 }}
          exit={{ opacity: 0, y: reduce ? 0 : -6 }}
          initial={{ opacity: 0, y: reduce ? 0 : 8 }}
          key={stage}
          transition={{ duration: reduce ? 0 : 0.2 }}
        >
          {stage === "complete" ? (
            <ContextualPrompts onPrompt={onPrompt} projectId={projectId} />
          ) : stage === "scanned" ? (
            <SetupChecklist onComplete={completeSetup} onPrompt={onPrompt} projectId={projectId} />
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
                  onCopied={() =>
                    trackEvent("setup_prompt_copied", {
                      project_id: projectId,
                      setup_ref: setupRef,
                    })
                  }
                  onCopyFailed={() =>
                    trackEvent("setup_prompt_copy_failed", { project_id: projectId })
                  }
                  onOpenClicked={(agent) =>
                    trackEvent("setup_prompt_open_clicked", {
                      agent,
                      project_id: projectId,
                      setup_ref: setupRef,
                    })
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
