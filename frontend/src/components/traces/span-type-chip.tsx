import { Icon } from "@/components/ui/icons";
import { LabelChip } from "@/components/ui/label-chip";
import { cn } from "@/lib/utils";
import { spanTypeLabel } from "./lib/span-search";

export function SpanTypeChip({ type }: { type: unknown }) {
  const label = spanTypeLabel(type);
  const Glyph =
    label === "Model"
      ? Icon.model
      : label === "Tool"
        ? Icon.tool
        : label === "Workflow"
          ? Icon.gitBranch
          : Icon.code;
  return (
    <LabelChip
      className={cn(
        "h-5 shrink-0 gap-1 whitespace-nowrap py-0",
        label === "Model"
          ? "border-cat-1/40 bg-cat-1/10 text-cat-1"
          : label === "Tool"
            ? "border-cat-2/40 bg-cat-2/10 text-cat-2"
            : label === "Workflow"
              ? "border-cat-3/40 bg-cat-3/10 text-cat-3"
              : "border-cat-4/40 bg-cat-4/10 text-cat-4"
      )}
      compact
    >
      <Glyph aria-hidden className="size-3 shrink-0" />
      <span>{label}</span>
    </LabelChip>
  );
}
