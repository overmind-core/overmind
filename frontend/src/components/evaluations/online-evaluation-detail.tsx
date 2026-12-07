import {
  Dialog,
  DialogBody,
  DialogContent,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import type { Capability, EvalMatrix } from "@/openapi";
import { CriteriaCard } from "./criteria-card";
export function OnlineEvaluationDetail({
  row,
  onClose,
}: {
  row: EvalMatrix | null;
  onClose: () => void;
  capability?: Capability;
}) {
  return (
    <Dialog onOpenChange={(open) => !open && onClose()} open={!!row}>
      <DialogContent size="lg">
        <DialogHeader>
          <DialogTitle>{row?.name}</DialogTitle>
        </DialogHeader>
        <DialogBody>
          {row && (
            <CriteriaCard
              criteria={[{ name: row.name, source: row.source, type: row.type }]}
              name={row.name}
              online
            />
          )}
        </DialogBody>
      </DialogContent>
    </Dialog>
  );
}
