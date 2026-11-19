import type { ReactNode } from "react";

import { type EntityKind, EntityLink } from "@/components/entity-ref";
import { ModelProviderChip } from "@/components/model-provider-chip";
import { Button } from "@/components/ui/button";
import { Icon, type IconName } from "@/components/ui/icons";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";

export type AssetReference = {
  kind: EntityKind;
  id: string;
  cellId?: string;
  evaluationFormat?: "decision";
};

export function AssetChip({
  label,
  value,
  icon,
  model,
  reference,
  projectId,
  onClick,
}: {
  label: string;
  value: string;
  icon: IconName;
  model?: string;
  reference?: AssetReference;
  projectId: string;
  onClick?: () => void;
}) {
  const Glyph = Icon[icon];
  const content = model ? (
    <ModelProviderChip
      className="h-auto border-0 bg-transparent p-0"
      color
      compact
      model={model}
      showProviderName={false}
    />
  ) : (
    <>
      <Glyph className="size-3 shrink-0 text-muted-foreground" />
      <span className="truncate">{value}</span>
    </>
  );
  const name = `${label}: ${value}`;
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        {reference ? (
          <Button
            asChild
            className="min-w-0 max-w-full justify-start"
            size="sm"
            variant="secondary"
          >
            <EntityLink
              {...reference}
              aria-label={name}
              className=""
              onClick={(event) => event.stopPropagation()}
              projectId={projectId}
            >
              {content}
            </EntityLink>
          </Button>
        ) : (
          <Button
            aria-label={name}
            className="min-w-0 max-w-full justify-start"
            disabled={!onClick}
            onClick={(event) => {
              event.stopPropagation();
              onClick?.();
            }}
            size="sm"
            variant="secondary"
          >
            {content}
          </Button>
        )}
      </TooltipTrigger>
      <TooltipContent>{name}</TooltipContent>
    </Tooltip>
  );
}

export function AssetRow({ children, label }: { children: ReactNode; label: string }) {
  return (
    <div aria-label={label} className="research-asset-row" role="group">
      {children}
    </div>
  );
}

export function FactChips({ facts }: { facts: [string, string][] }) {
  if (!facts.length) return null;
  return (
    <dl className="flex flex-wrap gap-1.5">
      {facts.map(([label, value]) => (
        <div
          className="inline-flex min-w-0 max-w-full items-center divide-x divide-border/70 overflow-hidden rounded-sm border border-border bg-wash-subtle text-xs"
          key={label}
        >
          <dt className="shrink-0 px-2 py-1 text-muted-foreground">{label}</dt>
          <dd className="min-w-0 break-words px-2 py-1 font-mono tabular-nums">{value}</dd>
        </div>
      ))}
    </dl>
  );
}
