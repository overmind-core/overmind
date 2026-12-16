import { useEffect, useState } from "react";

import { CONNECTORS } from "@/components/connectors";
import { ModelProviderChip } from "@/components/model-provider-chip";
import { Badge } from "@/components/ui/badge";
import { Card } from "@/components/ui/card";
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible";
import { Icon } from "@/components/ui/icons";
import { SectionCard } from "@/components/ui/section-card";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";

function ResultTable({ columns, rows }: { columns: string[]; rows: string[][] }) {
  return (
    <Table className="text-xs">
      <TableHeader>
        <TableRow>
          {columns.map((column) => (
            <TableHead className="h-8 text-xs" key={column}>
              {column}
            </TableHead>
          ))}
        </TableRow>
      </TableHeader>
      <TableBody>
        {rows.map((row) => (
          <TableRow key={row[0]}>
            {row.map((cell, index) => (
              <TableCell className="whitespace-normal" key={columns[index]}>
                {cell}
              </TableCell>
            ))}
          </TableRow>
        ))}
      </TableBody>
    </Table>
  );
}

function DemoJob({ integration }: { integration: "langfuse" | "langsmith" }) {
  const training = integration === "langfuse";
  const provider = training ? "Langfuse" : "LangSmith";
  const [step, setStep] = useState(0);
  useEffect(() => {
    if (window.matchMedia("(prefers-reduced-motion: reduce)").matches) {
      setStep(3);
      return;
    }
    const timers = [1400, 3400, 6000].map((delay, index) =>
      window.setTimeout(() => setStep(index + 1), delay)
    );
    return () => timers.forEach(window.clearTimeout);
  }, []);
  const done = step === 3;
  return (
    <Collapsible className="rounded-md border border-border bg-card p-2">
      <CollapsibleTrigger className="group flex min-h-7 w-full min-w-0 items-center gap-2 rounded-sm px-1 text-left text-xs hover:bg-wash focus-visible:outline-2 focus-visible:outline-ring">
        <img
          alt={provider}
          className="size-4 shrink-0 object-contain"
          src={CONNECTORS.find((connector) => connector.type === integration)?.logoUrl}
        />
        <span className="shrink-0 font-medium">
          {training ? "Train model" : "Regression replay"}
        </span>
        {training && (
          <ModelProviderChip
            className="shrink-0"
            compact
            model="Qwen/Qwen3.5-4B"
            showProviderName={false}
          />
        )}
        <span className="min-w-0 flex-1 truncate text-muted-foreground">
          {training
            ? done
              ? "Model ready for evaluation"
              : "Fine-tune from trace data"
            : done
              ? "Guard handled missing context"
              : "Check empty-result guard"}
        </span>
        <span
          aria-live="polite"
          className={`shrink-0 ${done ? "text-success" : "text-muted-foreground"}`}
        >
          {done ? "Done" : step === 0 ? "Queued" : "Running"}
        </span>
        <Icon.chevronRight className="size-3 shrink-0 text-muted-foreground transition-transform group-data-[state=open]:rotate-90 motion-reduce:transition-none" />
      </CollapsibleTrigger>
      <CollapsibleContent>
        <dl className="mt-2 space-y-3 border-t border-border px-1 pt-3 text-xs">
          <div>
            <dt className="mb-1 text-muted-foreground">Input</dt>
            <dd>
              {training
                ? "Curated Langfuse prompt-response pairs · held-out validation split"
                : "Latest failed run · empty-result guard enabled"}
            </dd>
          </div>
          <div>
            <dt className="mb-1 text-muted-foreground">Output</dt>
            <dd>
              {training
                ? done
                  ? "Fine-tuned model checkpoint ready for evaluation in Overmind."
                  : "Training on the prepared trace dataset."
                : done
                  ? "Asked for clarification instead of answering without documents."
                  : "Waiting for replay result."}
            </dd>
          </div>
        </dl>
        <p className="px-1 pt-3 text-xs text-muted-foreground">Simulated job · {provider}</p>
      </CollapsibleContent>
    </Collapsible>
  );
}

export function IntegrationResult({ integration }: { integration: string }) {
  if (integration === "langsmith" || integration === "langfuse")
    return <DemoJob integration={integration} />;
  if (integration === "huggingface") {
    return (
      <Card className="overflow-hidden">
        <ResultTable
          columns={["Text", "Intent"]}
          rows={[
            ["My card has not arrived yet", "card_arrival"],
            ["How do I change my PIN?", "change_pin"],
            ["A transfer is still pending", "pending_transfer"],
          ]}
        />
      </Card>
    );
  }
  if (integration === "braintrust") {
    return (
      <Card className="overflow-hidden">
        <ResultTable
          columns={["Example", "Baseline", "Revised"]}
          rows={[
            ["Ambiguous question", "Assumes intent", "Clarifies intent"],
            ["Policy lookup", "Cites source", "Cites source"],
            ["Long context", "Includes details", "Omits details"],
          ]}
        />
      </Card>
    );
  }
  if (integration === "galileo") {
    return (
      <SectionCard
        contentClassName="space-y-3"
        description="Example report · Galileo"
        icon={<Icon.file className="size-4" />}
        title="Grounding review"
      >
        <Badge size="chip" variant="warning">
          Unsupported claim
        </Badge>
        <blockquote className="border-l-2 border-warning pl-3 text-sm">
          “You can request a refund within 30 days.”
        </blockquote>
        <dl className="space-y-2 text-xs">
          <div>
            <dt className="text-muted-foreground">Evidence</dt>
            <dd>Retrieved documents contain no refund window.</dd>
          </div>
          <div>
            <dt className="text-muted-foreground">Suggested correction</dt>
            <dd>Ask for the applicable refund policy before answering.</dd>
          </div>
        </dl>
      </SectionCard>
    );
  }
  return null;
}
