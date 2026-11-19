import { useState } from "react";

import { useQuery } from "@tanstack/react-query";
import { AnimatePresence, motion, useReducedMotion } from "motion/react";

import apiClient from "@/client";
import type { ComposerDraft } from "@/components/assistant/assistant-composer";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Icon } from "@/components/ui/icons";
import { Progress } from "@/components/ui/progress";
import { useProjectDatasetsQuery } from "@/hooks/use-datasets";
import { cn } from "@/lib/utils";
import { ContextualPrompts } from "./contextual-prompts";

export function SetupChecklist({
  projectId,
  previewCompleted,
  onPrompt,
}: {
  projectId: string;
  previewCompleted?: number;
  onPrompt?: (draft: ComposerDraft) => void;
}) {
  const datasets = useProjectDatasetsQuery(projectId);
  const evalSets = useQuery({
    queryFn: async () => {
      // Eval sets are account-wide; inspect every page before declaring this project empty.
      for (let page = 1; ; page++) {
        const result = await apiClient.evalSets.evalSetsList({ page, pageSize: 100 });
        if (result.results.some((set) => set.project === projectId && !!set.rows?.length))
          return true;
        if (!result.next) return false;
      }
    },
    queryKey: ["eval-sets", "setup", projectId],
    refetchInterval: 30_000,
  });
  const training = useQuery({
    queryFn: async () =>
      (
        await apiClient.finetuningJobs.finetuningJobsList({
          pageSize: 1,
          project: projectId,
          status: "succeeded",
        })
      ).count > 0,
    queryKey: ["finetuning-jobs", projectId, "setup"],
    refetchInterval: 30_000,
  });
  const inference = useQuery({
    queryFn: async () =>
      (
        await apiClient.deployedModels.deployedModelsList({
          pageSize: 1,
          project: projectId,
          status: "ready",
        })
      ).count > 0,
    queryKey: ["deployed-models", "setup", projectId],
    refetchInterval: 30_000,
  });
  const steps = [
    {
      description: "Upload data to your project's dataset workspace.",
      done: datasets.data ? datasets.data.some((dataset) => dataset.rows > 0) : undefined,
      error: datasets.isError,
      id: "dataset",
      search: { create: true, projectId },
      title: "Upload dataset",
      to: "/datasets" as const,
    },
    {
      description: "Add datasets and graders to a saved eval set.",
      done: evalSets.data,
      error: evalSets.isError,
      id: "eval",
      search: { projectId, view: "sets" as const },
      title: "Create eval set",
      to: "/evaluations" as const,
    },
    {
      description: "Train a model on your dataset.",
      done: training.data,
      error: training.isError,
      id: "train",
      search: { projectId, train: true },
      title: "Train model",
      to: "/training" as const,
    },
    {
      description: "Deploy a model to an inference endpoint.",
      done: inference.data,
      error: inference.isError,
      id: "deploy",
      search: { projectId },
      title: "Deploy to inference",
      to: "/inference" as const,
    },
  ].map((step, index) =>
    previewCompleted === undefined
      ? step
      : { ...step, done: index < previewCompleted, error: false }
  );
  const reduce = useReducedMotion();
  const [selected, setSelected] = useState<string | null>(null);
  const [collapsed, setCollapsed] = useState(false);
  const completed = steps.filter((step) => step.done).length;
  const known = steps.every((step) => step.done !== undefined && !step.error);
  const next = steps.find((step) => !step.done)?.id;
  const open = selected ?? next;

  if (known && completed === steps.length)
    return <ContextualPrompts onPrompt={onPrompt} projectId={projectId} />;

  return (
    <Card aria-label="Setup guide" className="p-2" role="region">
      <button
        aria-expanded={!collapsed}
        className="flex w-full items-center justify-between gap-3 rounded-sm px-2 py-2 text-left text-sm hover:bg-wash-subtle"
        onClick={() => setCollapsed(!collapsed)}
        type="button"
      >
        <span>{completed === steps.length ? "Setup complete" : "Finish setting up"}</span>
        <span className="flex items-center gap-2 text-xs text-muted-foreground">
          {known ? `${completed} of ${steps.length} complete` : "Checking progress"}
          <Icon.chevronDown
            className={cn(
              "size-3 transition-transform motion-reduce:transition-none",
              !collapsed && "rotate-180"
            )}
          />
        </span>
      </button>
      <Progress
        className="mb-2"
        label="Setup progress"
        percent={known ? (completed / steps.length) * 100 : null}
      />
      <AnimatePresence initial={false}>
        {!collapsed && (
          <motion.ol
            animate={{ height: "auto", opacity: 1 }}
            className="overflow-hidden rounded-sm bg-wash-subtle"
            exit={{ height: 0, opacity: 0 }}
            initial={{ height: 0, opacity: 0 }}
            transition={{ duration: reduce ? 0 : 0.2 }}
          >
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
                    <span className="text-muted-foreground">
                      {step.error
                        ? "Status unavailable"
                        : step.done === undefined
                          ? "Checking"
                          : step.done
                            ? "Complete"
                            : "To do"}
                    </span>
                  </button>
                  <AnimatePresence initial={false}>
                    {expanded && (
                      <motion.div
                        animate={{ height: "auto", opacity: 1 }}
                        className="overflow-hidden"
                        exit={{ height: 0, opacity: 0 }}
                        initial={{ height: 0, opacity: 0 }}
                        transition={{ duration: reduce ? 0 : 0.2 }}
                      >
                        <div className="space-y-2 px-3 pb-3 pl-9">
                          <p className="text-xs text-muted-foreground">{step.description}</p>
                          <Button
                            onClick={() =>
                              onPrompt?.({
                                attach: step.id === "dataset",
                                prompt:
                                  {
                                    dataset:
                                      "Explore the attached data and help me prepare it for model training.",
                                    deploy:
                                      "Help me deploy my trained model to inference. Review the model and deployment options.",
                                    eval: "Help me create an eval set with suitable data and graders for my model.",
                                    train:
                                      "Help me train a model on my dataset. Review the data and propose a training plan.",
                                  }[step.id] ?? step.title,
                              })
                            }
                            size="sm"
                            variant="secondary"
                          >
                            {step.title}
                            <Icon.chevronRight />
                          </Button>
                        </div>
                      </motion.div>
                    )}
                  </AnimatePresence>
                </li>
              );
            })}
          </motion.ol>
        )}
      </AnimatePresence>
    </Card>
  );
}
