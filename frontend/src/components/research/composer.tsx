import { useState } from "react";

import {
  AssistantRuntimeProvider,
  ComposerPrimitive,
  type ThreadMessageLike,
  useExternalStoreRuntime,
} from "@assistant-ui/react";

import { WorkshopPrompt } from "@/components/datasets/workshop-prompt";
import { SourcePicker } from "@/components/research/source-picker";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import { Spinner } from "@/components/ui/spinner";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { errorMessage } from "@/lib/notify";
import type { ExperimentSource } from "@/openapi";

export function ExperimentComposer({
  projectId,
  onSubmit,
}: {
  projectId: string;
  onSubmit: (objective: string, sources: ExperimentSource[]) => Promise<void>;
}) {
  const [selected, setSelected] = useState<ExperimentSource[]>([]);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  const disabled = pending;
  const runtime = useExternalStoreRuntime<ThreadMessageLike>({
    convertMessage: (message) => message,
    isSendDisabled: disabled,
    messages: [],
    onNew: async (message) => {
      const objective = message.content
        .filter((p) => p.type === "text")
        .map((p) => p.text)
        .join("\n")
        .trim();
      if (!objective || disabled) return;
      setPending(true);
      setError("");
      try {
        await onSubmit(objective, selected);
      } catch (e) {
        setError(errorMessage(e));
        runtime.thread.composer.setText(objective);
      } finally {
        setPending(false);
      }
    },
  });
  return (
    <AssistantRuntimeProvider runtime={runtime}>
      <WorkshopPrompt
        formProps={{ "aria-label": "Create an experiment" }}
        inputProps={{
          "aria-label": "Research request",
          disabled: pending,
          id: "workshop-intent",
          placeholder: "What would you like to explore?",
        }}
      >
        {error && <Alert className="col-span-full mt-2 w-auto">{error}</Alert>}
        <div className="contents">
          <div className="col-start-1 row-start-1">
            <SourcePicker
              disabled={pending}
              iconOnly
              onChange={setSelected}
              projectId={projectId}
              selected={selected}
            />
          </div>
          <ul
            aria-label="Attached data"
            className="workshop-attachments col-span-full row-start-2 mt-2 flex min-w-0 items-center gap-1.5 overflow-x-auto empty:hidden"
          >
            {selected.map((s) => (
              <li
                className="workshop-attachment flex h-7 max-w-44 shrink-0 items-center gap-1 rounded-sm border border-border/70 bg-card pl-1.5 pr-0.5 text-xs text-muted-foreground"
                key={s.id}
              >
                <Icon.dataset className="size-3.5 shrink-0 text-cat-2" />
                <span className="truncate" title={s.name}>
                  {s.name}
                </span>
                <Button
                  aria-label={`Remove ${s.name} from chat`}
                  className="workshop-attachment-remove text-muted-foreground transition-opacity"
                  disabled={pending}
                  onClick={() => setSelected((prev) => prev.filter((v) => v.id !== s.id))}
                  size="icon-xs"
                  type="button"
                  variant="ghost"
                >
                  <Icon.close />
                </Button>
              </li>
            ))}
          </ul>
          <Tooltip>
            <TooltipTrigger asChild>
              <span
                className="col-start-3 row-start-1 inline-flex shrink-0 rounded-sm outline-none focus-visible:ring-2 focus-visible:ring-ring/60"
                tabIndex={disabled ? 0 : undefined}
              >
                <ComposerPrimitive.Send asChild>
                  <Button
                    aria-label="Send"
                    disabled={disabled}
                    size="icon-sm"
                    type="button"
                    variant="send"
                  >
                    {pending ? <Spinner size="sm" /> : <Icon.send />}
                  </Button>
                </ComposerPrimitive.Send>
              </span>
            </TooltipTrigger>
            <TooltipContent>Send</TooltipContent>
          </Tooltip>
        </div>
      </WorkshopPrompt>
    </AssistantRuntimeProvider>
  );
}
