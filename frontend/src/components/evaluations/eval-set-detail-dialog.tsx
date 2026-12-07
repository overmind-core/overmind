import { CriteriaCard } from "@/components/evaluations/criteria-card";
import {
  Dialog,
  DialogBody,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { useEvalMatrixQuery } from "@/hooks/use-evaluations";
import type { EvalSet } from "@/openapi";

export function EvalSetDetailDialog({
  set,
  onClose,
}: {
  set: EvalSet | null;
  onClose: () => void;
}) {
  const matrix = useEvalMatrixQuery(set?.project);
  const ids = new Set(set?.rows ?? []);
  const rows = (matrix.data ?? []).filter((row) => ids.has(row.id));
  return (
    <Dialog
      onOpenChange={(open) => {
        if (!open) onClose();
      }}
      open={!!set}
    >
      <DialogContent size="lg">
        <DialogHeader>
          <div>
            <DialogTitle>{set?.name}</DialogTitle>
            <DialogDescription>{set?.criteria?.length ?? ids.size} criteria</DialogDescription>
          </div>
        </DialogHeader>
        <DialogBody>
          <CriteriaCard
            criteria={
              set?.criteria ??
              rows.map((row) => ({ name: row.name, source: row.source, type: row.type }))
            }
            name={set?.name ?? "Benchmark"}
          />
        </DialogBody>
      </DialogContent>
    </Dialog>
  );
}
