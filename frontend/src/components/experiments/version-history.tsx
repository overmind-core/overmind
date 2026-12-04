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
import type { ExperimentRevision } from "@/openapi";

/** Each saved version, newest first, with its note and what it changed; one is viewed, and
 *  an earlier one can be restored as the new live version. */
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
  onSelect: (number: number) => void;
  onRestore: (number: number) => void;
}) {
  const displayed = selected ?? live;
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
          {revisions.map((revision) => (
            <DropdownMenuItem
              disabled={disabled}
              key={revision.number}
              onSelect={() => onSelect(revision.number)}
            >
              v{revision.number}
            </DropdownMenuItem>
          ))}
        </DropdownMenuContent>
      </DropdownMenu>
      <ol className="max-h-96 space-y-1 overflow-y-auto overscroll-contain">
        {revisions.map((revision) => (
          <li key={revision.number}>
            <Collapsible>
              <CollapsibleTrigger asChild>
                <button
                  className="flex w-full items-start gap-2 rounded-sm p-2 text-left text-xs hover:bg-accent focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"
                  type="button"
                >
                  <Badge variant={revision.number === live ? "success" : "neutral"}>
                    {`v${revision.number}${revision.number === live ? " Live" : ""}`}
                  </Badge>
                  <span className="min-w-0 flex-1 break-words whitespace-pre-wrap">
                    {revision.note || `Version ${revision.number}`}
                  </span>
                  <DateTime
                    className="shrink-0 text-muted-foreground"
                    compact
                    value={revision.createdAt}
                  />
                </button>
              </CollapsibleTrigger>
              <CollapsibleContent className="space-y-2 border-l border-border px-3 py-2 text-xs">
                <DateTime exact value={revision.createdAt} />
                {revision.changes.map((change) => (
                  <div
                    className="break-words whitespace-pre-wrap"
                    key={`${change.detail}:${change.label}`}
                  >
                    {change.detail}{" "}
                    <Badge className="max-w-full break-words whitespace-normal" variant="neutral">
                      {change.label}
                    </Badge>
                  </div>
                ))}
              </CollapsibleContent>
            </Collapsible>
          </li>
        ))}
      </ol>
      {selected !== null && selected !== live && (
        <Button disabled={disabled} onClick={() => onRestore(selected)} size="sm" variant="outline">
          Restore version {selected}
        </Button>
      )}
    </section>
  );
}
