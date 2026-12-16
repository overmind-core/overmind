import { LabelChip } from "@/components/ui/label-chip";

export function SpanErrorChip({ descendant = false }: { descendant?: boolean }) {
  return (
    <LabelChip
      className="h-5 shrink-0 border-destructive/40 bg-destructive/10 py-0 text-destructive"
      compact
      title={descendant ? "A descendant span has an error" : "This span has an error"}
    >
      {descendant ? "Child error" : "Error"}
    </LabelChip>
  );
}
