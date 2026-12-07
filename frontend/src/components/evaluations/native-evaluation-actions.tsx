import { useState } from "react";

import { useMutation, useQueryClient } from "@tanstack/react-query";

import api from "@/client";
import { Button } from "@/components/ui/button";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { Icon } from "@/components/ui/icons";
import { Spinner } from "@/components/ui/spinner";
import { evaluationCancelling } from "@/lib/native-evaluation";
import type { NativeEvaluation } from "@/openapi";

export function NativeEvaluationActions({ plan }: { plan: NativeEvaluation }) {
  const [open, setOpen] = useState(false);
  const client = useQueryClient();
  const cancel = useMutation({
    mutationFn: () => api.nativeEvaluations.nativeEvaluationsCancelCreate({ id: plan.id }),
    onSuccess: (updated) => {
      for (const prefix of ["decision-comparison", "native-evaluation"])
        client.setQueryData([prefix, plan.id], updated);
      void client.invalidateQueries({ queryKey: ["eval-runs"] });
      void client.invalidateQueries({ queryKey: ["native-evaluation-launches"] });
    },
  });
  if (evaluationCancelling(plan))
    return (
      <span
        className="inline-flex items-center gap-1.5 text-xs text-muted-foreground"
        role="status"
      >
        <Spinner size="sm" />
        Cancelling
      </span>
    );
  if (["draft", "prepared", "completed", "cancelled"].includes(plan.state)) return null;
  return (
    <ConfirmDialog
      cancelLabel="Keep run"
      confirmLabel="Cancel run"
      description="Stop this benchmark and its active model calls. Completed results remain available."
      destructive
      error={cancel.error}
      isPending={cancel.isPending}
      keepOpenOnError
      onConfirm={() => cancel.mutateAsync().then(() => undefined)}
      onOpenChange={(next) => {
        setOpen(next);
        if (next) cancel.reset();
      }}
      open={open}
      title="Cancel this benchmark?"
      trigger={
        <Button size="sm" variant="secondary">
          <Icon.close />
          Cancel run
        </Button>
      }
    />
  );
}
