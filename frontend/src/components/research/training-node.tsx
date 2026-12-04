import { useState } from "react";

import { ModelProviderChip } from "@/components/model-provider-chip";
import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import type { EditorBlock } from "./canvas-document";
import type { ExperimentDocument, NodeReceipt } from "./document";
import { modelCandidates, nodeInputs, trainingWork } from "./node-overview-data";
import { NodeRecipe } from "./node-recipe";
import { trainingJob, useTrainingCampaign } from "./training-campaign";
import { TrainingExecution } from "./training-execution";

function ActiveTraining({
  work,
  onInspect,
}: {
  work: { campaign: string; job: string };
  onInspect: () => void;
}) {
  const owner = useTrainingCampaign(work.campaign);
  const job = trainingJob(owner.data?.record, work.job);
  const [open, setOpen] = useState(true);
  return (
    <TrainingExecution
      embedded
      job={job}
      key={job}
      onInspect={onInspect}
      onOpenChange={setOpen}
      open={open}
    />
  );
}

export function TrainingNode({
  block,
  document,
  receipt,
  locked,
  onChange,
  onEdit,
  onInspect,
}: {
  block: EditorBlock;
  document: ExperimentDocument;
  receipt?: NodeReceipt;
  locked: boolean;
  onChange: (block: EditorBlock) => void;
  onEdit: () => void;
  onInspect: () => void;
}) {
  const work = receipt?.current ? trainingWork(receipt) : undefined;
  const models = modelCandidates(document, block.id);
  const inputs = nodeInputs(document, block.id).filter((input) => input.port !== "model");
  return (
    <div className="nodrag nopan space-y-3">
      <div className="flex items-start gap-2">
        <div className="min-w-0 flex-1 space-y-1">
          {models.length ? (
            models.map((model) =>
              model.model ? (
                <ModelProviderChip
                  className="h-auto border-0 bg-transparent p-0 text-sm"
                  key={model.id}
                  model={model.model}
                  showProviderName={false}
                />
              ) : (
                <p className="text-sm" key={model.id}>
                  {model.title}
                </p>
              )
            )
          ) : (
            <p className="text-sm text-muted-foreground">Select a model</p>
          )}
        </div>
        <Popover>
          <PopoverTrigger asChild>
            <Button aria-label="Training configuration" size="icon-xs" variant="ghost">
              <Icon.settings />
            </Button>
          </PopoverTrigger>
          <PopoverContent align="end" className="max-h-96 w-80 space-y-3 overflow-y-auto">
            <h3 className="text-sm font-medium">Configuration</h3>
            <dl className="space-y-1 text-xs">
              {inputs.map((input) => (
                <div className="flex justify-between gap-3" key={`${input.port}:${input.id}`}>
                  <dt className="text-muted-foreground">
                    {input.port === "data" ? "Training data" : input.port}
                  </dt>
                  <dd className="text-right">{input.title}</dd>
                </div>
              ))}
            </dl>
            <NodeRecipe block={block} locked={locked} onChange={onChange} receipt={receipt} />
            <Button onClick={onEdit} size="xs" variant="secondary">
              {locked ? "View all settings" : "Edit all settings"}
            </Button>
          </PopoverContent>
        </Popover>
      </div>
      {work ? (
        <ActiveTraining onInspect={onInspect} work={work} />
      ) : (
        <p className="py-2 text-xs text-muted-foreground">
          {receipt?.current ? "Waiting for training run" : "Not run"}
        </p>
      )}
    </div>
  );
}
