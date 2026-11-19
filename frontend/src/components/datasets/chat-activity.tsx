import { ThinkingState } from "@/components/ai-components/thinking-state";
import { Icon, type IconName } from "@/components/ui/icons";
import type { WorkshopMessage } from "@/openapi";

export function activityIcon(tool?: string): IconName {
  if (tool === "python" || tool === "execute_python") return "python";
  if (["training", "train"].includes(tool ?? "")) return "finetuning";
  if (["benchmark", "evaluate", "score", "review"].includes(tool ?? "")) return "eval";
  if (["inspect_source", "data", "asset", "transform", "split"].includes(tool ?? ""))
    return "dataset";
  if (["serving", "publish", "predict", "prediction"].includes(tool ?? "")) return "inference";
  if (["delegate", "message_agent", "inspect_agent"].includes(tool ?? "")) return "agent";
  if (["explore_context", "history", "search"].includes(tool ?? "")) return "search";
  if (tool === "experiment") return "gitBranch";
  return "code";
}

export function ActivityLines({
  messages,
  label,
}: {
  messages: WorkshopMessage[];
  label?: string;
}) {
  return (
    <div className="flex min-w-0 flex-col items-start gap-1.5">
      {label && <ThinkingState label={label} showTimer={false} steps={[]} variant="inline" />}
      {messages
        .filter((message) => ["preparing", "running"].includes(message.status))
        .map((message) => {
          const Glyph = Icon[activityIcon(message.tool)];
          return (
            <span
              className="inline-flex min-w-0 max-w-full items-center gap-2 py-1 text-xs text-muted-foreground"
              key={message.id}
            >
              <Glyph className="size-3 shrink-0" />
              <span className="truncate">{message.text}</span>
            </span>
          );
        })}
    </div>
  );
}
