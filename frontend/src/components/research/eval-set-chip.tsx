import { useState } from "react";

import { useQuery } from "@tanstack/react-query";

import api from "@/client";
import { EvalSetDetailDialog } from "@/components/evaluations/eval-set-detail-dialog";
import { AssetChip } from "./asset-chip";

export function EvalSetChip({ id, projectId }: { id: string; projectId: string }) {
  const [open, setOpen] = useState(false);
  const query = useQuery({
    queryFn: () => api.evalSets.evalSetsRetrieve({ id }),
    queryKey: ["eval-set", id],
    staleTime: 30_000,
  });
  return (
    <>
      <AssetChip
        icon="eval"
        label="Eval set"
        onClick={
          query.data ? () => setOpen(true) : query.isError ? () => void query.refetch() : undefined
        }
        projectId={projectId}
        value={query.data?.name ?? (query.isError ? "Retry" : "Loading…")}
      />
      {open && query.data && (
        <EvalSetDetailDialog onClose={() => setOpen(false)} set={query.data} />
      )}
    </>
  );
}
