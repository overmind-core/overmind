import type { NativeEvaluation } from "@/openapi";

export function evaluationCancelling(plan: NativeEvaluation) {
  return !!plan.config?.cancellation && !["completed", "cancelled"].includes(plan.state);
}

export function evaluationPolling(plan?: NativeEvaluation) {
  return (
    !!plan &&
    (evaluationCancelling(plan) ||
      ["queued", "running", "preparing", "waiting_for_checkpoint"].includes(plan.state))
  );
}
