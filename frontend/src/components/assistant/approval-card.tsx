import { type ReactNode, useId, useState } from "react";

import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import { Input } from "@/components/ui/input";
import { cn } from "@/lib/utils";

export interface ApprovalField {
  label: string;
  value: string;
}

const SHOWN = 4;

/** Something the agent asks a person to allow: what it is, the facts it rests on, and
 *  Approve or Deny with what to do instead. */
export function ApprovalCard({
  title,
  detail,
  fields,
  icon,
  disabled = false,
  onDecide,
}: {
  title: string;
  detail?: string;
  fields: ApprovalField[];
  icon?: ReactNode;
  disabled?: boolean;
  onDecide: (approved: boolean, reason: string) => Promise<unknown>;
}) {
  const titleId = useId();
  const [all, setAll] = useState(false);
  const [denying, setDenying] = useState(false);
  const [reason, setReason] = useState("");
  const [sending, setSending] = useState(false);
  const [failed, setFailed] = useState(false);
  const locked = disabled || sending;
  const decide = async (approved: boolean) => {
    if (locked) return;
    setSending(true);
    setFailed(false);
    try {
      await onDecide(approved, approved ? "" : reason.trim());
    } catch {
      setFailed(true);
      setDenying(false);
    } finally {
      setSending(false);
    }
  };
  const shown = all ? fields : fields.slice(0, SHOWN);
  const more = fields.length - SHOWN;
  return (
    <section
      aria-labelledby={titleId}
      className="relative flex w-full max-w-md min-w-0 animate-in flex-col rounded-md border border-border bg-card p-2.5 text-foreground duration-300 ease-out fade-in-0 slide-in-from-bottom-2 motion-reduce:animate-none"
      data-slot="approval-card"
    >
      <div className="flex min-w-0 items-start gap-2">
        <span
          className={cn(
            "inline-flex size-6 flex-none items-center justify-center rounded-md",
            icon ? "bg-muted text-foreground" : "bg-warning/10 text-warning"
          )}
        >
          {icon ?? <Icon.lock aria-hidden className="size-3.5" />}
        </span>
        <div className="flex min-w-0 flex-1 flex-col pt-1">
          <span className="truncate text-sm leading-4 font-medium" id={titleId}>
            {title}
          </span>
          {detail && (
            <span className="line-clamp-2 pt-0.5 text-xs leading-4 text-pretty text-muted-foreground">
              {detail}
            </span>
          )}
        </div>
      </div>
      {fields.length > 0 && (
        <div className="pt-2">
          <div className="flex min-w-0 flex-col overflow-hidden rounded-md bg-muted px-2.5 py-2 text-xs leading-4">
            <dl className="m-0 grid min-w-0 grid-cols-[auto_minmax(0,1fr)] gap-x-4 gap-y-1.5">
              {shown.map((field) => (
                <div className="col-span-2 grid grid-cols-subgrid" key={field.label}>
                  <dt className="max-w-28 truncate text-muted-foreground" title={field.label}>
                    {field.label}
                  </dt>
                  <dd
                    className={cn(
                      "m-0 min-w-0 break-words whitespace-pre-wrap",
                      !all && "line-clamp-3"
                    )}
                  >
                    {field.value}
                  </dd>
                </div>
              ))}
            </dl>
            {more > 0 && (
              <button
                aria-expanded={all}
                className="-mx-2.5 mt-2 -mb-2 flex cursor-pointer items-center justify-between gap-2 border-t border-border/70 px-2.5 py-1.5 text-start text-xs leading-4 text-muted-foreground outline-none transition-colors hover:bg-accent/50 hover:text-foreground focus-visible:bg-accent/50 focus-visible:text-foreground motion-reduce:transition-none"
                onClick={() => setAll(!all)}
                type="button"
              >
                {all ? "Show less" : `${more} more`}
                <Icon.chevronDown
                  aria-hidden
                  className={cn(
                    "size-3 flex-none transition-[rotate] duration-200 motion-reduce:transition-none",
                    all && "rotate-180"
                  )}
                />
              </button>
            )}
          </div>
        </div>
      )}
      <div className="flex min-h-7 min-w-0 flex-wrap items-center justify-end gap-x-2 gap-y-1.5 pt-2">
        {failed && (
          <span className="me-auto text-xs leading-4 text-error" role="alert">
            Couldn't send. Try again.
          </span>
        )}
        {denying ? (
          <form
            className="flex min-w-0 flex-1 basis-56 items-center gap-1.5"
            onSubmit={(event) => {
              event.preventDefault();
              void decide(false);
            }}
          >
            <Input
              aria-label="Reason for denying"
              autoComplete="off"
              autoFocus
              className="min-w-0 flex-1"
              disabled={locked}
              onChange={(event) => setReason(event.target.value)}
              placeholder="What should it do instead?"
              size="xs"
              value={reason}
            />
            <Button disabled={locked} size="xs" type="submit">
              Deny
            </Button>
          </form>
        ) : (
          <div className="flex flex-none items-center gap-1.5">
            <Button
              disabled={locked}
              onClick={() => setDenying(true)}
              size="xs"
              type="button"
              variant="secondary"
            >
              Deny
            </Button>
            <Button disabled={locked} onClick={() => void decide(true)} size="xs" type="button">
              Approve
            </Button>
          </div>
        )}
      </div>
    </section>
  );
}
