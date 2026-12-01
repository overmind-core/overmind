// Adapted from AI SDK Agents tool-call-approval; source access recorded in NOTICE.md.
import type { ReactNode } from "react";
import { useEffect, useId, useRef, useState } from "react";

import { AnimatePresence, motion, useReducedMotion } from "motion/react";

import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import { Input } from "@/components/ui/input";
import { cn } from "@/lib/utils";

export type ToolCallApprovalStatus = "pending" | "approved" | "denied" | "cancelled";

export type ToolCallApprovalField = { label: string; value: string };

type ToolCallApprovalProps = {
  title: string;
  detail?: string;
  fields: ToolCallApprovalField[];
  status: ToolCallApprovalStatus;
  icon?: ReactNode;
  disabled?: boolean;
  onDecide: (approved: boolean, reason: string) => Promise<void>;
};

const VISIBLE_FIELDS = 4;
// Three lines of the preview's 16px leading.
const CLAMP_PX = 48;

const STATUS_WORD: Record<ToolCallApprovalStatus, string | null> = {
  approved: "Approved",
  cancelled: "Cancelled",
  denied: "Denied",
  pending: null,
};

// Content fades ahead of the clip, so no line of text is cut in half.
const Collapse = ({ children, id, open }: { children: ReactNode; id?: string; open: boolean }) => (
  <div
    className={cn(
      "grid transition-[grid-template-rows,opacity] ease-out motion-reduce:transition-none",
      open
        ? "grid-rows-[1fr] opacity-100 duration-[260ms]"
        : "grid-rows-[0fr] opacity-0 duration-200"
    )}
    id={id}
    inert={!open}
  >
    {/* The margin and padding cancel out, leaving room for a focus ring. */}
    <div className="-m-1 min-h-0 overflow-hidden p-1">{children}</div>
  </div>
);

const MarkWell = ({ icon, status }: { icon?: ReactNode; status: ToolCallApprovalStatus }) => {
  const reduce = useReducedMotion();
  const hidden = reduce ? { opacity: 0 } : { filter: "blur(4px)", opacity: 0, scale: 0.25 };
  const mark = status === "pending" ? "icon" : status === "approved" ? "approved" : "denied";
  return (
    <span
      className={cn(
        "relative inline-flex size-6 flex-none items-center justify-center rounded-md transition-colors duration-200 ease-out motion-reduce:transition-none",
        mark === "icon" && (icon ? "bg-muted text-foreground" : "bg-warning/10 text-warning"),
        mark === "approved" && "bg-success/10 text-success",
        mark === "denied" && "bg-muted text-muted-foreground"
      )}
      data-mark={mark}
      data-slot="tool-call-approval-icon"
    >
      <AnimatePresence initial={false} mode="popLayout">
        <motion.span
          animate={reduce ? { opacity: 1 } : { filter: "blur(0px)", opacity: 1, scale: 1 }}
          className="absolute inset-0 inline-flex items-center justify-center"
          exit={hidden}
          initial={hidden}
          key={mark}
          transition={
            reduce ? { duration: 0.15 } : { bounce: 0, duration: 0.3, type: "spring" as const }
          }
        >
          {mark === "icon" && (icon ?? <Icon.lock aria-hidden className="size-3.5" />)}
          {mark === "approved" && <Icon.success aria-hidden className="size-3.5" />}
          {mark === "denied" && <Icon.close aria-hidden className="size-3.5" />}
        </motion.span>
      </AnimatePresence>
    </span>
  );
};

const FieldValue = ({
  expanded,
  field,
  onOverflow,
}: {
  expanded: boolean;
  field: ToolCallApprovalField;
  onOverflow: (label: string, overflows: boolean) => void;
}) => {
  const inner = useRef<HTMLSpanElement>(null);
  const [full, setFull] = useState<number | null>(null);
  const { label } = field;

  useEffect(() => {
    const element = inner.current;
    if (!element || typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(() => {
      setFull(element.offsetHeight);
      onOverflow(label, element.offsetHeight > CLAMP_PX + 1);
    });
    observer.observe(element);
    return () => observer.disconnect();
  }, [label, onOverflow]);

  const overflows = full !== null && full > CLAMP_PX + 1;
  return (
    <span
      className={cn(
        "block min-w-0 overflow-hidden text-foreground transition-[max-height] duration-[260ms] ease-out motion-reduce:transition-none",
        overflows && !expanded && "[mask-image:linear-gradient(#000_calc(100%-16px),transparent)]"
      )}
      style={{ maxHeight: expanded && full ? full : CLAMP_PX }}
    >
      <span className="block break-words whitespace-pre-wrap" ref={inner}>
        {field.value}
      </span>
    </span>
  );
};

const FieldRow = ({
  expanded,
  field,
  onOverflow,
}: {
  expanded: boolean;
  field: ToolCallApprovalField;
  onOverflow: (label: string, overflows: boolean) => void;
}) => (
  <div className="col-span-2 grid grid-cols-subgrid pt-1.5 first:pt-0">
    <dt className="max-w-28 truncate text-muted-foreground" title={field.label}>
      {field.label}
    </dt>
    <dd className="m-0 min-w-0">
      <FieldValue expanded={expanded} field={field} onOverflow={onOverflow} />
    </dd>
  </div>
);

export const ToolCallApproval = ({
  title,
  detail,
  fields,
  status,
  icon,
  disabled = false,
  onDecide,
}: ToolCallApprovalProps) => {
  const [expanded, setExpanded] = useState(false);
  const [recordOpen, setRecordOpen] = useState(false);
  const [reasoning, setReasoning] = useState(false);
  const [draft, setDraft] = useState("");
  const [sending, setSending] = useState(false);
  const [sendFailed, setSendFailed] = useState(false);
  const [overflowing, setOverflowing] = useState<readonly string[]>([]);
  const titleId = useId();
  const bodyId = useId();
  const reduce = useReducedMotion();

  const pending = status === "pending";
  const word = STATUS_WORD[status];
  const quiet = status === "denied" || status === "cancelled";
  const shownFields = fields.slice(0, VISIBLE_FIELDS);
  const moreFields = fields.slice(VISIBLE_FIELDS);
  const canExpand = moreFields.length > 0 || overflowing.length > 0;
  const openable = !pending && fields.length > 0;
  const rowOpen = openable && recordOpen;
  const locked = disabled || sending;

  const [handleOverflow] = useState(() => (label: string, overflows: boolean) => {
    setOverflowing((current) => {
      if (current.includes(label) === overflows) return current;
      return overflows ? [...current, label] : current.filter((item) => item !== label);
    });
  });

  const decide = async (approved: boolean) => {
    if (locked || !pending) return;
    setSending(true);
    setSendFailed(false);
    try {
      await onDecide(approved, approved ? "" : draft.trim());
    } catch {
      setSendFailed(true);
      setReasoning(false);
    } finally {
      setSending(false);
    }
  };

  const moreLabel = expanded
    ? "Show less"
    : moreFields.length > 0
      ? `${moreFields.length} more`
      : "Show all";

  return (
    <section
      aria-labelledby={titleId}
      className="fade-in-0 slide-in-from-bottom-2 relative flex w-full max-w-md min-w-0 animate-in flex-col rounded-md border border-border bg-card p-2.5 text-foreground duration-300 ease-out motion-reduce:animate-none"
      data-slot="tool-call-approval"
      data-status={status}
    >
      <div className="relative flex min-w-0 items-start gap-2">
        {openable && (
          <button
            aria-controls={rowOpen ? bodyId : undefined}
            aria-expanded={rowOpen}
            aria-label={`${title}, ${(word ?? "").toLowerCase()}. ${rowOpen ? "Hide" : "Show"} what was asked`}
            className="peer absolute -inset-1.5 cursor-pointer rounded-md border-0 bg-transparent p-0 outline-none focus-visible:ring-1 focus-visible:ring-ring"
            onClick={() => setRecordOpen((open) => !open)}
            type="button"
          />
        )}
        <MarkWell icon={icon} status={status} />
        <div className="pointer-events-none relative flex min-w-0 flex-1 flex-col pt-1">
          <span
            className={cn(
              "truncate text-sm leading-4 font-medium transition-colors duration-200",
              quiet && "text-muted-foreground"
            )}
            id={titleId}
          >
            {title}
          </span>
          <Collapse open={pending && !!detail}>
            <span className="line-clamp-2 block pt-0.5 text-xs leading-4 text-pretty text-muted-foreground">
              {detail}
            </span>
          </Collapse>
        </div>
        {word && (
          <span className="pointer-events-none relative inline-flex h-6 flex-none items-center gap-1.5 text-xs leading-none text-muted-foreground peer-hover:text-foreground">
            <motion.span
              animate={{ opacity: 1, y: 0 }}
              initial={reduce ? false : { opacity: 0, y: 4 }}
              transition={{ duration: 0.2, ease: "easeOut" }}
            >
              {word}
            </motion.span>
            {openable && (
              <Icon.chevronDown
                aria-hidden
                className={cn(
                  "size-3 flex-none transition-[rotate] duration-150 ease-out motion-reduce:transition-none",
                  !rowOpen && "-rotate-90"
                )}
              />
            )}
          </span>
        )}
      </div>

      {fields.length > 0 && (
        <Collapse id={bodyId} open={pending || rowOpen}>
          <div className="pt-2">
            <div className="flex min-w-0 flex-col overflow-hidden rounded-md bg-muted px-2.5 py-2 text-xs leading-4">
              <dl className="m-0 grid min-w-0 grid-cols-[auto_minmax(0,1fr)] gap-x-4">
                {shownFields.map((field) => (
                  <FieldRow
                    expanded={expanded}
                    field={field}
                    key={field.label}
                    onOverflow={handleOverflow}
                  />
                ))}
                {expanded &&
                  moreFields.map((field) => (
                    <FieldRow
                      expanded
                      field={field}
                      key={field.label}
                      onOverflow={handleOverflow}
                    />
                  ))}
              </dl>
              {canExpand && (
                <button
                  aria-expanded={expanded}
                  className="-mx-2.5 mt-2 -mb-2 flex cursor-pointer items-center justify-between gap-2 border-x-0 border-t border-b-0 border-solid border-border/70 bg-transparent px-2.5 py-1.5 text-start text-xs leading-4 text-muted-foreground outline-none transition-colors duration-150 ease-out hover:bg-accent/50 hover:text-foreground focus-visible:bg-accent/50 focus-visible:text-foreground motion-reduce:transition-none"
                  onClick={() => setExpanded((open) => !open)}
                  type="button"
                >
                  {moreLabel}
                  <Icon.chevronDown
                    aria-hidden
                    className={cn(
                      "size-3 flex-none transition-[rotate] duration-200 ease-out motion-reduce:transition-none",
                      expanded && "rotate-180"
                    )}
                  />
                </button>
              )}
            </div>
          </div>
        </Collapse>
      )}

      <Collapse open={pending}>
        <div className="flex min-h-7 min-w-0 flex-wrap items-center justify-end gap-x-2 gap-y-1.5 pt-2">
          {sendFailed && (
            <span className="me-auto text-xs leading-4 text-error" role="alert">
              Couldn't send. Try again.
            </span>
          )}
          {reasoning ? (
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
                onChange={(event) => setDraft(event.target.value)}
                placeholder="What should it do instead?"
                size="xs"
                value={draft}
              />
              <Button disabled={locked} size="xs" type="submit">
                Deny
              </Button>
            </form>
          ) : (
            <div className="flex flex-none items-center gap-1.5">
              <Button
                disabled={locked}
                onClick={() => setReasoning(true)}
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
      </Collapse>

      <output aria-live="polite" className="sr-only">
        {pending ? `Approval needed: ${title}` : `${title}: ${word}`}
      </output>
    </section>
  );
};
