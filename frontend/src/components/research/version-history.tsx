import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible";
import { DateTime } from "@/components/ui/datetime";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Icon } from "@/components/ui/icons";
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
  const ordered = [...revisions].sort((a, b) => b.number - a.number);
  const displayed = selected ?? live;
  const current = ordered.find((revision) => revision.number === selected);
  return (
    <section aria-label="Version history" className="min-w-0 space-y-2">
      <DropdownMenu>
        <DropdownMenuTrigger asChild>
          <Button disabled={disabled} size="sm" variant="outline">
            v{displayed}
            <Icon.chevronDown className="size-3" />
          </Button>
        </DropdownMenuTrigger>
        <DropdownMenuContent>
          {ordered.map((revision) => (
            <DropdownMenuItem
              disabled={disabled}
              key={revision.number}
              onSelect={() => onSelect(revision)}
            >
              v{revision.number}
            </DropdownMenuItem>
          ))}
        </DropdownMenuContent>
      </DropdownMenu>
      <ol className="max-h-96 space-y-1 overflow-y-auto overscroll-contain">
        {ordered.map((revision, index) => {
          const changes = revisionChanges(revision.document, ordered[index + 1]?.document);
          return (
            <li key={revision.number}>
              <Collapsible>
                <CollapsibleTrigger asChild>
                  <button
                    className="flex w-full items-start gap-2 rounded-sm p-2 text-left text-xs hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                    type="button"
                  >
                    <Badge variant={revision.number === live ? "success" : "neutral"}>
                      {`v${revision.number}${revision.number === live ? " Live" : ""}`}
                    </Badge>
                    <span className="min-w-0 flex-1 whitespace-pre-wrap break-words">
                      {revision.note || `Version ${revision.number}`}
                    </span>
                    <DateTime
                      className="shrink-0 text-muted-foreground"
                      compact
                      value={revision.created_at}
                    />
                  </button>
                </CollapsibleTrigger>
                <CollapsibleContent className="space-y-2 border-l border-border px-3 py-2 text-xs">
                  <DateTime exact value={revision.created_at} />
                  {changes.map((change) => (
                    <div className="whitespace-pre-wrap break-words" key={change.id}>
                      {change.detail}{" "}
                      <Badge className="max-w-full whitespace-normal break-words" variant="neutral">
                        {change.label}
                      </Badge>
                    </div>
                  ))}
                </CollapsibleContent>
              </Collapsible>
            </li>
          );
        })}
      </ol>
      {current && current.number !== live && (
        <Button disabled={disabled} onClick={() => onRestore(current)} size="sm" variant="outline">
          Restore version {current.number}
        </Button>
      )}
    </section>
  );
}
