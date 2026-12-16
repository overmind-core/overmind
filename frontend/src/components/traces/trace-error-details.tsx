import { TerminalOutput } from "@/components/ai-components/terminal-result";
import { useCopy } from "@/components/ui/block-actions";
import { Button } from "@/components/ui/button";
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible";
import { Icon } from "@/components/ui/icons";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import type { TraceErrorDetails } from "@/openapi";
import { SpanErrorChip } from "./span-error-chip";

export function TraceErrorDetailsView({ details }: { details: TraceErrorDetails }) {
  const types = [...new Set(details.records.map((record) => record.type).filter(Boolean))];
  const messages = [
    ...new Set(details.records.map((record) => record.message).filter(Boolean)),
  ].map((message) => {
    const type = details.records.find((record) => record.message === message && record.type)?.type;
    return type && !message.startsWith(type) ? `${type}: ${message}` : message;
  });
  const stacks = [...new Set(details.records.map((record) => record.stacktrace).filter(Boolean))];
  const text = [
    ...types,
    ...Object.entries(details.context).map(([key, value]) => `${key}: ${value}`),
    ...(messages.length ? messages : [details.summary]),
    ...stacks,
  ].join("\n\n");
  const { copied, copy } = useCopy(text || "No error message captured");
  return (
    <section aria-label="Error details" className="min-w-0 shrink-0 px-3 py-1">
      <Collapsible
        className="min-w-0 rounded-md border border-destructive/40 bg-card p-2"
        defaultOpen
      >
        <div className="flex min-h-6 min-w-0 items-center gap-2">
          <CollapsibleTrigger
            aria-label="Error message"
            className="group flex min-w-0 flex-1 items-center gap-2 rounded-sm text-left focus-visible:ring-2 focus-visible:ring-ring"
          >
            <Icon.chevronRight
              aria-hidden
              className="size-3 shrink-0 text-muted-foreground group-data-[state=open]:rotate-90"
            />
            <SpanErrorChip />
            <span className="truncate font-mono text-xs font-medium" title={types.join(" · ")}>
              {types.join(" · ") || "Trace error"}
            </span>
          </CollapsibleTrigger>
          <Tooltip>
            <TooltipTrigger asChild>
              <Button aria-label="Copy error details" onClick={copy} size="icon-xs" variant="ghost">
                {copied ? <Icon.success /> : <Icon.copy />}
              </Button>
            </TooltipTrigger>
            <TooltipContent>{copied ? "Copied" : "Copy error details"}</TooltipContent>
          </Tooltip>
        </div>
        <CollapsibleContent className="mt-2 min-w-0 space-y-2">
          <TerminalOutput
            label="Error message output"
            output={
              messages.length
                ? messages.join("\n\n")
                : details.summary || "No error message captured"
            }
            status="failed"
          />
          {stacks.map((stack, index) => (
            <Collapsible className="min-w-0" key={stack}>
              <CollapsibleTrigger className="group flex w-full items-center gap-2 rounded-sm py-1 text-left text-xs text-muted-foreground hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring">
                <Icon.chevronRight
                  aria-hidden
                  className="size-3 group-data-[state=open]:rotate-90"
                />
                Stack trace{stacks.length > 1 ? ` ${index + 1}` : ""}
              </CollapsibleTrigger>
              <CollapsibleContent className="mt-1">
                <TerminalOutput label={`Stack trace ${index + 1}`} output={stack} status="failed" />
              </CollapsibleContent>
            </Collapsible>
          ))}
          {Object.keys(details.context).length > 0 && (
            <Collapsible>
              <CollapsibleTrigger className="group flex w-full items-center gap-2 rounded-sm py-1 text-left text-xs text-muted-foreground hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring">
                <Icon.chevronRight
                  aria-hidden
                  className="size-3 group-data-[state=open]:rotate-90"
                />
                Context
              </CollapsibleTrigger>
              <CollapsibleContent>
                <dl className="mt-1 grid grid-cols-[minmax(0,1fr)_minmax(0,2fr)] gap-x-3 gap-y-1 rounded-sm border border-border bg-background p-2 text-xs">
                  {Object.entries(details.context).map(([key, value]) => (
                    <div className="contents" key={key}>
                      <dt className="break-all text-muted-foreground">{key}</dt>
                      <dd className="whitespace-pre-wrap break-all font-mono">{value}</dd>
                    </div>
                  ))}
                </dl>
              </CollapsibleContent>
            </Collapsible>
          )}
        </CollapsibleContent>
      </Collapsible>
    </section>
  );
}
