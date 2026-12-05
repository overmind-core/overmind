import { useMemo } from "react";

import { type CommitEntry, CommitHistory } from "@/components/ai-components/commit-history";
import { Button } from "@/components/ui/button";
import { type ExperimentRevision, revisionChanges } from "./document";

export function VersionHistory({
  revisions,
  live,
  selected,
  disabled,
  onSelect,
  onRestore,
}: {
  revisions: ExperimentRevision[];
  live: number;
  selected: number | null;
  disabled: boolean;
  onSelect: (revision: ExperimentRevision) => void;
  onRestore: (revision: ExperimentRevision) => void;
}) {
  const ordered = useMemo(() => [...revisions].sort((a, b) => b.number - a.number), [revisions]);
  const displayedVersion = selected ?? live;
  const commits = useMemo<CommitEntry[]>(
    () =>
      ordered.map((revision, index) => {
        const changes = revisionChanges(revision.document, ordered[index + 1]?.document);
        return {
          commits: changes.map((change) => ({
            id: `${revision.number}-${change.id}`,
            title: [`${change.detail} `, { label: change.label, path: change.id, type: "file" }],
          })),
          id: String(revision.number),
          tag: {
            label: `v${revision.number}${revision.number === displayedVersion ? " Live" : ""}`,
            tone: revision.number === displayedVersion ? "done" : "neutral",
          },
          timestamp: revision.created_at,
          title: revision.note || `Version ${revision.number}`,
        };
      }),
    [ordered, displayedVersion]
  );
  const current = ordered.find((revision) => revision.number === selected);
  return (
    <div className="min-w-0">
      <CommitHistory
        branch={`v${displayedVersion}`}
        branches={ordered.map((revision) => ({
          commitCount: ordered.length,
          commits,
          name: `v${revision.number}`,
        }))}
        className="border-0 bg-transparent p-0"
        classNames={{ list: "max-h-96 overflow-y-auto overscroll-contain" }}
        disabled={disabled}
        onBranchChange={(name) => {
          const revision = ordered.find((item) => name === `v${item.number}`);
          if (revision && !disabled) onSelect(revision);
        }}
      />
      {current && current.number !== live && (
        <Button disabled={disabled} onClick={() => onRestore(current)} size="sm" variant="outline">
          Restore version {current.number}
        </Button>
      )}
    </div>
  );
}
