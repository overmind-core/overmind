import { useQuery } from "@tanstack/react-query";

import apiClient from "@/client";
import type { ComposerDraft } from "@/components/assistant/assistant-composer";
import { Button } from "@/components/ui/button";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import type { Activity } from "@/openapi";

export function recentPrompts(activity: Pick<Activity, "assets">[]): string[] {
  const prompts: string[] = [];
  for (const event of activity) {
    for (const asset of event.assets) {
      const name = asset.label.replace(/\s+/g, " ").trim().slice(0, 60);
      if (!name) continue;
      const prompt = {
        capability: `Help me test and improve “${name}”.`,
        dataset: `Explore “${name}” and suggest how to use it for training.`,
        evaluation: `Review “${name}” and explain what I should improve next.`,
        experiment: `Review “${name}” and suggest the next step.`,
        training_job: `Review “${name}” and help me choose the next training experiment.`,
      }[asset.kind];
      if (prompt && !prompts.includes(prompt)) prompts.push(prompt);
      if (prompts.length === 3) return prompts;
    }
  }
  for (const prompt of [
    "Help me find useful data for my next training run.",
    "Help me compare my latest model results.",
    "Suggest the next experiment to improve my model.",
  ]) {
    if (prompts.length === 3) break;
    prompts.push(prompt);
  }
  return prompts;
}

export function ContextualPrompts({
  projectId,
  onPrompt,
}: {
  projectId: string;
  onPrompt?: (draft: ComposerDraft) => void;
}) {
  const activity = useQuery({
    queryFn: () => apiClient.activity.activityList({ limit: 20, project: projectId }),
    queryKey: ["activity", "suggestions", projectId],
    refetchInterval: 30_000,
    staleTime: 30_000,
  });
  return (
    <div aria-label="Suggested prompts" className="grid grid-cols-3 gap-2">
      {recentPrompts(activity.data?.results ?? []).map((prompt) => (
        <Tooltip key={prompt}>
          <TooltipTrigger asChild>
            <Button
              className="h-auto min-w-0 justify-start bg-wash-raised px-3 py-2 text-left text-xs font-normal"
              onClick={() => {
                const dataset = activity.data?.results
                  .flatMap((event) => event.assets)
                  .find(
                    (asset) =>
                      asset.kind === "dataset" &&
                      prompt.includes(`“${asset.label.replace(/\s+/g, " ").trim().slice(0, 60)}”`)
                  );
                onPrompt?.({ prompt, ...(dataset ? { datasetId: dataset.id } : {}) });
              }}
              variant="secondary"
            >
              <span className="line-clamp-2 whitespace-normal break-words">{prompt}</span>
            </Button>
          </TooltipTrigger>
          <TooltipContent>{prompt}</TooltipContent>
        </Tooltip>
      ))}
    </div>
  );
}
