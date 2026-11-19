import { useNavigate } from "@tanstack/react-router";

import api from "@/client";
import { NotebookCellContent, type UsePurpose } from "@/components/datasets/notebook/cell";
import { partitionLabels } from "@/components/datasets/notebook/output";
import { downloadExport } from "@/hooks/use-datasets";
import { notify } from "@/lib/notify";
import type { PreparationNode } from "@/openapi";

export function ExperimentWorkshopCell({
  entry,
  active,
  terminal,
  selected,
  onSelect,
}: {
  entry: PreparationNode;
  active: boolean;
  terminal: boolean;
  selected: boolean;
  onSelect: () => void;
}) {
  const navigate = useNavigate();
  const handOff = async (purpose: UsePurpose) => {
    try {
      const dataset = await api.datasets.datasetsRetrieve({ id: entry.dataset });
      const shared = { capabilityId: dataset.capability ?? undefined, projectId: dataset.project };
      if (purpose === "optimise") {
        await navigate({
          search: { ...shared, datasetId: entry.dataset, optimize: true },
          to: "/optimiser",
        });
      } else {
        await navigate({
          search: {
            ...shared,
            ...(purpose === "train"
              ? { datasetId: entry.dataset }
              : { evalDatasetId: entry.dataset }),
            train: true,
          },
          to: "/training",
        });
      }
    } catch (error) {
      notify.error(error, "Could not open dataset");
    }
  };
  return (
    <NotebookCellContent
      actions={{
        onExport: (format) =>
          void downloadExport(
            entry.dataset,
            entry.cell.id,
            format,
            `${entry.datasetName}-${entry.cell.version || "source"}`
          ).catch((error) => notify.error(error, "Export failed")),
        onUse: (purpose) => void handOff(purpose),
      }}
      active={active}
      capabilities={[]}
      capabilityName=""
      cell={entry.cell}
      datasetId={entry.dataset}
      editable={false}
      intent={entry.intent}
      onSelect={onSelect}
      roleLabel={partitionLabels[entry.role] || entry.role}
      selected={selected}
      terminal={terminal}
    />
  );
}
