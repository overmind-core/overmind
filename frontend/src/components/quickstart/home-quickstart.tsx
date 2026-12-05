import { useState } from "react";

import { useQuery } from "@tanstack/react-query";

import { trackEvent } from "@/analytics";
import apiClient from "@/client";
import type { ComposerDraft } from "@/components/assistant/assistant-composer";
import { PromptAgentActions } from "@/components/quickstart/prompt-agent-actions";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Icon } from "@/components/ui/icons";
import { Progress } from "@/components/ui/progress";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { config } from "@/config";
import { useOnboardingMilestones } from "@/hooks/use-activity";
import { onboardingPrompt } from "@/lib/mcp-setup";
import { cn } from "@/lib/utils";
import type { Activity, ProjectSetup } from "@/openapi";

const STEP_PROMPTS: Record<string, string> = {
  dataset: "Explore the attached data and help me prepare it for model training.",
  deploy: "Help me deploy my trained model to inference. Review the model and deployment options.",
  eval: "Help me create an eval set with suitable data and graders for my model.",
  train: "Help me train a model on my dataset. Review the data and propose a training plan.",
};
const GENERIC = [
  "Help me find useful data for my next training run.",
  "Help me compare my latest model results.",
  "Suggest the next experiment to improve my model.",
];
// Suggestions read the newest activity; a name is cut so a prompt stays one line.
const ACTIVITY_EVENTS = 20;
const NAME_CHARS = 60;

/** Three prompts from what the project did last, padded with general ones. */
export function recentPrompts(activity: Pick<Activity, "assets">[]) {
  const prompts: { prompt: string; datasetId?: string }[] = [];
  for (const event of activity)
    for (const asset of event.assets) {
      const name = asset.label.replace(/\s+/g, " ").trim().slice(0, NAME_CHARS);
      const prompt = name
        ? {
            capability: `Help me test and improve “${name}”.`,
            dataset: `Explore “${name}” and suggest how to use it for training.`,
            evaluation: `Review “${name}” and explain what I should improve next.`,
            experiment: `Review how “${name}” went and suggest what to try next.`,
            training_job: `Review “${name}” and help me choose the next training experiment.`,
          }[asset.kind]
        : undefined;
      if (prompt && !prompts.some((item) => item.prompt === prompt))
        prompts.push({ prompt, ...(asset.kind === "dataset" ? { datasetId: asset.id } : {}) });
      if (prompts.length === 3) return prompts;
    }
  for (const prompt of GENERIC) if (prompts.length < 3) prompts.push({ prompt });
  return prompts;
}

function SetupGuide({
  setup,
  onPrompt,
}: {
  setup: ProjectSetup;
  onPrompt: (draft: ComposerDraft) => void;
}) {
  const steps = [
    {
      description: "Upload data to your project's dataset workspace.",
      done: setup.dataset,
      id: "dataset",
      title: "Upload dataset",
    },
    {
      description: "Add datasets and graders to a saved eval set.",
      done: setup.evalSet,
      id: "eval",
      title: "Create eval set",
    },
    {
      description: "Train a model on your dataset.",
      done: setup.trained,
      id: "train",
      title: "Train model",
    },
    {
      description: "Deploy a model to an inference endpoint.",
      done: setup.deployed,
      id: "deploy",
      title: "Deploy to inference",
    },
  ];
  const [selected, setSelected] = useState<string | null>(null);
  const [collapsed, setCollapsed] = useState(false);
  const completed = steps.filter((step) => step.done).length;
  const open = selected ?? steps.find((step) => !step.done)?.id;
  return (
    <Card aria-label="Setup guide" className="p-2" role="region">
      <button
        aria-expanded={!collapsed}
        className="flex w-full items-center justify-between gap-3 rounded-sm px-2 py-2 text-left text-sm hover:bg-wash-subtle"
        onClick={() => setCollapsed(!collapsed)}
        type="button"
      >
        <span>Finish setting up</span>
        <span className="flex items-center gap-2 text-xs text-muted-foreground">
          {completed} of {steps.length} complete
          <Icon.chevronDown
            className={cn("size-3 transition-transform", !collapsed && "rotate-180")}
          />
        </span>
      </button>
      <Progress
        className="mb-2"
        label="Setup progress"
        percent={(completed / steps.length) * 100}
      />
      {!collapsed && (
        <ol className="overflow-hidden rounded-sm bg-wash-subtle">
          {steps.map((step) => {
            const expanded = open === step.id;
            return (
              <li
                className={cn("rounded-sm", expanded && "bg-card ring-1 ring-inset ring-border")}
                key={step.id}
              >
                <button
                  aria-expanded={expanded}
                  className="flex w-full items-center gap-2 rounded-sm px-3 py-2 text-left text-xs hover:bg-wash-subtle"
                  onClick={() => setSelected(expanded ? "" : step.id)}
                  type="button"
                >
                  {step.done ? (
                    <Icon.success className="size-4 text-success" />
                  ) : (
                    <span aria-hidden="true" className="size-4 rounded-sm border border-border" />
                  )}
                  <span className="flex-1">{step.title}</span>
                  <span className="text-muted-foreground">{step.done ? "Complete" : "To do"}</span>
                </button>
                {expanded && (
                  <div className="space-y-2 px-3 pb-3 pl-9">
                    <p className="text-xs text-muted-foreground">{step.description}</p>
                    <Button
                      onClick={() =>
                        onPrompt({ attach: step.id === "dataset", prompt: STEP_PROMPTS[step.id] })
                      }
                      size="sm"
                      variant="secondary"
                    >
                      {step.title}
                      <Icon.chevronRight />
                    </Button>
                  </div>
                )}
              </li>
            );
          })}
        </ol>
      )}
    </Card>
  );
}

function Suggestions({
  activity,
  onPrompt,
}: {
  activity: Pick<Activity, "assets">[];
  onPrompt: (draft: ComposerDraft) => void;
}) {
  return (
    <div aria-label="Suggested prompts" className="grid grid-cols-3 gap-2">
      {recentPrompts(activity).map((item) => (
        <Tooltip key={item.prompt}>
          <TooltipTrigger asChild>
            <Button
              className="h-auto min-w-0 justify-start bg-wash-raised px-3 py-2 text-left text-xs font-normal"
              onClick={() => onPrompt(item)}
              variant="secondary"
            >
              <span className="line-clamp-2 whitespace-normal break-words">{item.prompt}</span>
            </Button>
          </TooltipTrigger>
          <TooltipContent>{item.prompt}</TooltipContent>
        </Tooltip>
      ))}
    </div>
  );
}

/** Which quickstart Home shows. Nothing until the setup and the stage's own data have
 *  loaded: a stage that a later answer would replace is never shown. */
export function quickstartStage({
  setup,
  error,
  milestonesLoading,
  activityLoading,
}: {
  setup: ProjectSetup | undefined;
  error: boolean;
  milestonesLoading: boolean;
  activityLoading: boolean;
}): "error" | "pending" | "install" | "guide" | "suggestions" {
  // A failed poll keeps the stage the last answer chose.
  if (!setup) return error ? "error" : "pending";
  if (!setup.scanned) return milestonesLoading ? "pending" : "install";
  if (!(setup.dataset && setup.evalSet && setup.trained && setup.deployed)) return "guide";
  return activityLoading ? "pending" : "suggestions";
}

/** Below the Home composer: the install prompt until the repository is scanned, then the
 *  four-step setup guide, then prompts from recent activity. Each fills the composer.
 *  The server decides which in one answer, and a stage shows only once the data it reads
 *  has loaded, so a reload never shows a stage that a later answer replaces. */
export function HomeQuickstart({
  projectId,
  onPrompt,
}: {
  projectId: string;
  onPrompt: (draft: ComposerDraft) => void;
}) {
  const project = useQuery({
    queryFn: () => apiClient.projectSetup.projectSetupRetrieve({ project: projectId }),
    queryKey: ["project-setup", projectId],
    refetchInterval: 30_000,
  });
  // Started with the setup, not after it: each stage's data loads in parallel.
  const milestones = useOnboardingMilestones(projectId, "agent");
  const activity = useQuery({
    queryFn: () => apiClient.activity.activityList({ limit: ACTIVITY_EVENTS, project: projectId }),
    queryKey: ["activity", "suggestions", projectId],
    refetchInterval: 30_000,
    staleTime: 30_000,
  });
  const stage = quickstartStage({
    activityLoading: activity.isLoading,
    error: project.isError,
    milestonesLoading: milestones.isLoading,
    setup: project.data,
  });
  if (stage === "error")
    return <p className="text-xs text-muted-foreground">Setup status unavailable</p>;
  if (stage === "pending") return null;
  if (stage === "guide" && project.data)
    return <SetupGuide onPrompt={onPrompt} setup={project.data} />;
  if (stage === "suggestions")
    return <Suggestions activity={activity.data?.results ?? []} onPrompt={onPrompt} />;
  const steps = milestones.data;
  const completed = steps?.filter((step) => step.completedAt).length ?? 0;
  const next = steps?.find((step) => !step.completedAt);
  const last = steps?.filter((step) => step.completedAt).at(-1);
  const prompt = onboardingPrompt(window.location.origin, config.apiUrl, { projectId });
  const status = milestones.isError
    ? "Installation status unavailable"
    : !steps
      ? "Loading installation status"
      : completed > 0
        ? next
          ? `Next: ${next.label}`
          : "Waiting for repository scan"
        : "Listening for your coding agent";
  return (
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
          onCopyFailed={() => trackEvent("setup_prompt_copy_failed", { project_id: projectId })}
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
                milestones.isError
                  ? "size-1.5 rounded-sm bg-warning"
                  : "size-1.5 rounded-sm bg-primary"
              }
            />
            {status}
          </span>
          {!milestones.isError && !!steps?.length && (
            <span className="text-muted-foreground">
              {completed} / {steps.length} stages
            </span>
          )}
        </div>
        {!milestones.isError && !!steps?.length && (
          <Progress
            label={`${completed} of ${steps.length} installation stages complete`}
            percent={(completed / steps.length) * 100}
          />
        )}
        {last && !milestones.isError && (
          <p className="text-xs text-muted-foreground">Completed: {last.label}</p>
        )}
      </div>
    </section>
  );
}
