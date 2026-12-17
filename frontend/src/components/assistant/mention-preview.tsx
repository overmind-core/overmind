import { useLayoutEffect, useRef, useState } from "react";

import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import { Spinner } from "@/components/ui/spinner";
import {
  activeCellOf,
  isVisibleDatasetColumn,
  useDatasetQuery,
  useRowsQuery,
} from "@/hooks/use-datasets";
import type { MentionChoice, MentionEntity } from "@/lib/entity-mentions";
import { SourceIcon } from "./mention-textarea";
import { EvaluationPeek, TrainingPeek } from "./run-preview";

function sampleText(value: unknown): string {
  if (value == null) return "—";
  if (typeof value !== "object") return String(value);
  const turns = Array.isArray(value) ? value : "messages" in value ? value.messages : null;
  if (Array.isArray(turns)) {
    const turn = turns.find((t) => t?.role === "user") ?? turns[0];
    if (typeof turn?.content === "string") return turn.content;
  }
  return JSON.stringify(value);
}

function DatasetPeek({ id }: { id: string }) {
  const dataset = useDatasetQuery(id);
  const cell = activeCellOf(dataset.data);
  const page = useRowsQuery(id, cell?.id, { limit: 5, offset: 0 }, !!cell);
  if (dataset.isError || page.isError)
    return <p className="text-muted-foreground">Preview unavailable</p>;
  if (dataset.isLoading || page.isLoading) return <Spinner size="sm" />;
  if (!cell || !page.data) return <p className="text-muted-foreground">No ready version</p>;
  const columns = page.data.columns.filter(isVisibleDatasetColumn);
  const visible = columns.slice(0, 5);
  return (
    <div className="space-y-2">
      <div className="text-muted-foreground">
        {[cell.version, `${page.data.total.toLocaleString()} rows`, `${columns.length} columns`]
          .filter(Boolean)
          .join(" · ")}
      </div>
      {!!visible.length && (
        <div className="overflow-x-auto rounded-sm border border-border/70">
          <table className="w-full table-fixed text-left" style={{ minWidth: visible.length * 92 }}>
            <thead className="bg-wash-subtle text-muted-foreground">
              <tr>
                {visible.map((c) => (
                  <th className="truncate px-2 py-1 font-medium" key={c.name} title={c.name}>
                    {c.name}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {page.data.rows.map((row) => (
                <tr className="border-t border-border/60" key={row._index}>
                  {visible.map((c) => {
                    const display = sampleText(row[c.name]).slice(0, 160);
                    return (
                      <td className="truncate px-2 py-1" key={c.name} title={display}>
                        {display}
                      </td>
                    );
                  })}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}

export function MentionPreview({
  entities: mentions,
  locked,
}: {
  entities: MentionEntity[];
  locked: boolean;
}) {
  const [selected, setSelected] = useState<string>();
  const [hidden, setHidden] = useState<string[]>([]);
  const retained = hidden.filter((href) => mentions.some((item) => item.href === href));
  if (retained.length !== hidden.length) setHidden(retained);
  const entities = mentions.filter(
    ({ group, href }) =>
      !hidden.includes(href) &&
      group !== "Agents" &&
      group !== "Integrations" &&
      group !== "Capabilities"
  );
  const current = entities.find((item) => item.href === selected) ?? entities.at(-1);
  if (!current) return null;
  return (
    <section
      aria-label="Source preview"
      className="mt-2 min-w-0 space-y-2 rounded-md border border-border/70 bg-card p-3 text-xs"
    >
      <div className="flex items-center gap-2">
        <SourceIcon entity={current} group={current.group} />
        <a
          className="min-w-0 truncate text-sm font-medium hover:underline"
          href={current.href}
          rel="noopener noreferrer"
          target="_blank"
        >
          {current.label}
        </a>
        <span className="shrink-0 text-muted-foreground">{current.group}</span>
        <div className="ml-auto flex shrink-0 items-center gap-1">
          {entities.length > 1 && (
            <>
              <Button
                aria-label="Previous source"
                onClick={() => setSelected(entities.at(entities.indexOf(current) - 1)?.href)}
                size="icon-xs"
                type="button"
                variant="ghost"
              >
                <Icon.chevronLeft />
              </Button>
              <span className="text-muted-foreground">
                {entities.indexOf(current) + 1}/{entities.length}
              </span>
              <Button
                aria-label="Next source"
                onClick={() =>
                  setSelected(entities[(entities.indexOf(current) + 1) % entities.length].href)
                }
                size="icon-xs"
                type="button"
                variant="ghost"
              >
                <Icon.chevronRight />
              </Button>
            </>
          )}
          <Button
            aria-label={`Close preview for ${current.label}`}
            disabled={locked}
            onClick={() => setHidden([...hidden, current.href])}
            size="icon-xs"
            type="button"
            variant="ghost"
          >
            <Icon.close />
          </Button>
        </div>
      </div>
      {current.group === "Datasets" ? (
        <DatasetPeek id={current.id} key={current.id} />
      ) : current.group === "Evaluations" ? (
        <EvaluationPeek id={current.id} />
      ) : current.group === "Training runs" ? (
        <TrainingPeek id={current.id} />
      ) : (
        <p className="line-clamp-2 break-words text-muted-foreground">
          {[current.status, current.description || current.model || current.id]
            .filter(Boolean)
            .join(" · ")}
        </p>
      )}
    </section>
  );
}

export function SourceChoices({
  choice,
  highlighted,
  onChoose,
  locked,
}: {
  choice: MentionChoice;
  highlighted: number;
  onChoose: (item?: MentionEntity) => void;
  locked: boolean;
}) {
  const list = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    list.current?.children.item(highlighted)?.scrollIntoView({ block: "nearest" });
  }, [highlighted]);
  return (
    <section
      aria-label="Matching sources"
      className="mt-2 rounded-md border border-border/70 bg-card p-2 text-xs"
      onMouseDown={(event) => event.preventDefault()}
    >
      <div className="flex items-center gap-2 px-1 pb-1">
        <span className="truncate font-medium">{choice.options[0].label}</span>
        <span className="shrink-0 text-muted-foreground">{choice.options.length} matches</span>
        <Button
          aria-label="Keep as plain text"
          className="ml-auto"
          disabled={locked}
          onClick={() => onChoose()}
          size="icon-xs"
          type="button"
          variant="ghost"
        >
          <Icon.close />
        </Button>
      </div>
      <div className="max-h-28 overflow-auto" ref={list}>
        {choice.options.map((item, index) => (
          <button
            className="flex w-full items-center gap-2 rounded-sm p-1 text-left hover:bg-foreground/10 data-[active=true]:bg-foreground/10"
            data-active={index === highlighted}
            disabled={locked}
            key={item.href}
            onClick={() => onChoose(item)}
            type="button"
          >
            <SourceIcon entity={item} group={item.group} />
            <span className="truncate">{item.description || item.group}</span>
            <span className="ml-auto text-muted-foreground">{item.id.slice(0, 8)}</span>
          </button>
        ))}
      </div>
    </section>
  );
}
