// Adapted from AI SDK Agents Message Actions; see NOTICE.md.
import { useEffect, useState } from "react";

import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { notify } from "@/lib/notify";

export function MessageActions({
  text,
  onQuote,
  copyLabel = "Copy response",
}: {
  text: string;
  onQuote?: () => void;
  copyLabel?: string;
}) {
  const [copied, setCopied] = useState(false);
  useEffect(() => {
    if (!copied) return;
    const timer = setTimeout(() => setCopied(false), 1600);
    return () => clearTimeout(timer);
  }, [copied]);
  return (
    <div aria-label="Message actions" className="flex items-center gap-0.5" role="group">
      <Tooltip>
        <TooltipTrigger asChild>
          <Button
            aria-label={copied ? "Copied" : copyLabel}
            className="text-muted-foreground hover:text-foreground"
            disabled={!text.trim()}
            onClick={async () => {
              try {
                await navigator.clipboard.writeText(text);
                setCopied(true);
              } catch (error) {
                notify.error(error, "Could not copy response");
              }
            }}
            size="icon-xs"
            variant="ghost"
          >
            {copied ? <Icon.success className="text-success" /> : <Icon.copy />}
          </Button>
        </TooltipTrigger>
        <TooltipContent>{copied ? "Copied" : copyLabel}</TooltipContent>
      </Tooltip>
      {onQuote && (
        <Tooltip>
          <TooltipTrigger asChild>
            <Button
              aria-label="Quote in follow-up"
              onClick={onQuote}
              size="icon-xs"
              variant="ghost"
            >
              <Icon.session />
            </Button>
          </TooltipTrigger>
          <TooltipContent>Quote in follow-up</TooltipContent>
        </Tooltip>
      )}
      <span aria-live="polite" className="sr-only">
        {copied ? "Response copied" : ""}
      </span>
    </div>
  );
}
