import { EvalLibrary } from "@/components/evaluations/eval-library";
import type { Capability } from "@/openapi";
export function OnlineEvaluationsTab({
  capabilityId,
  projectId,
}: {
  capabilityId: string;
  capability: Capability;
  projectId: string;
}) {
  return <EvalLibrary capabilityId={capabilityId} online projectId={projectId} />;
}
