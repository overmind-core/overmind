import { useRef, useState } from "react";

import { AnimatePresence, motion, useReducedMotion } from "motion/react";

import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import { Spinner } from "@/components/ui/spinner";
import { cn } from "@/lib/utils";

export const invitationEmails = (text: string) => [
  ...new Set(
    text
      .split(/[\s,;]+/)
      .map((x) => x.trim().toLowerCase())
      .filter(Boolean)
  ),
];
const validEmail = (email: string) => /^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email);

export function InviteMembers({
  existing,
  onInvite,
}: {
  existing: string[];
  onInvite: (email: string) => Promise<void>;
}) {
  const [draft, setDraft] = useState("");
  const [emails, setEmails] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState("");
  const [errors, setErrors] = useState<string[]>([]);
  const field = useRef<HTMLInputElement>(null);
  const reduce = useReducedMotion();
  const known = new Set(existing.map((email) => email.toLowerCase()));
  const commit = (text: string) => {
    const incoming = invitationEmails(text);
    setEmails((current) => [
      ...new Set([...current, ...incoming.filter((email) => !known.has(email))]),
    ]);
    setDraft("");
    setNotice(
      incoming.some((email) => known.has(email)) ? "Existing members and invitations left out." : ""
    );
  };
  const pending = [...new Set([...emails, ...invitationEmails(draft)])].filter(
    (email) => !known.has(email)
  );
  const valid = pending.length > 0 && pending.every(validEmail);
  async function submit() {
    if (!valid || busy) return;
    setBusy(true);
    setErrors([]);
    const failed: string[] = [];
    const failures: string[] = [];
    for (const email of pending) {
      try {
        await onInvite(email);
      } catch (error) {
        failed.push(email);
        failures.push(`${email}: ${error instanceof Error ? error.message : "Could not invite"}`);
      }
    }
    setEmails(failed);
    setDraft("");
    setErrors(failures);
    setNotice(`${pending.length - failed.length} added or invited.`);
    setBusy(false);
  }
  return (
    <form
      className="space-y-3"
      onSubmit={(event) => {
        event.preventDefault();
        void submit();
      }}
    >
      <h2 className="text-base">Invite people</h2>
      <div className="flex min-h-24 flex-wrap content-start gap-1.5 rounded-md border border-border bg-background p-2 focus-within:ring-1 focus-within:ring-ring">
        <AnimatePresence initial={false}>
          {emails.map((email) => (
            <motion.span
              animate={{ opacity: 1, scale: 1 }}
              className={cn(
                "inline-flex max-w-full items-center gap-1 rounded-md px-2 py-1 text-sm",
                validEmail(email) ? "bg-muted" : "bg-destructive/10 text-destructive"
              )}
              exit={{ opacity: 0, scale: 0.95 }}
              initial={reduce ? false : { opacity: 0, scale: 0.95 }}
              key={email}
            >
              <button
                className="truncate"
                disabled={busy}
                onClick={() => {
                  setEmails((current) => current.filter((x) => x !== email));
                  setDraft(email);
                  field.current?.focus();
                }}
                type="button"
              >
                {email}
              </button>
              <button
                aria-label={`Remove ${email}`}
                disabled={busy}
                onClick={() => setEmails((current) => current.filter((x) => x !== email))}
                type="button"
              >
                <Icon.close className="size-3" />
              </button>
            </motion.span>
          ))}
        </AnimatePresence>
        <input
          aria-label="Invitation emails"
          className="h-8 min-w-32 flex-1 bg-transparent px-1 text-sm outline-none"
          disabled={busy}
          id="add-user-email"
          inputMode="email"
          onBlur={() => draft.trim() && commit(draft)}
          onChange={(event) => setDraft(event.target.value)}
          onKeyDown={(event) => {
            if (["Enter", ",", ";", "Tab"].includes(event.key) && draft.trim()) {
              event.preventDefault();
              commit(draft);
            }
            if (event.key === "Backspace" && !draft && emails.length) {
              setDraft(emails.at(-1) ?? "");
              setEmails((current) => current.slice(0, -1));
            }
          }}
          onPaste={(event) => {
            event.preventDefault();
            commit(`${draft} ${event.clipboardData.getData("text")}`);
          }}
          placeholder="Emails, separated by commas"
          ref={field}
          value={draft}
        />
      </div>
      <p className="text-xs leading-relaxed text-muted-foreground">
        Members have full project access. New accounts join when they sign in.
      </p>
      <div className="flex items-center justify-between gap-3">
        <output aria-live="polite" className="text-xs text-muted-foreground">
          {notice ||
            (pending.some((email) => !validEmail(email))
              ? "Select an invalid address to fix it."
              : `${pending.length} to invite`)}
        </output>
        <Button disabled={!valid || busy} size="sm" type="submit">
          {busy && <Spinner />}Invite{pending.length ? ` ${pending.length}` : ""}
        </Button>
      </div>
      {errors.map((error) => (
        <p className="text-xs text-destructive" key={error} role="alert">
          {error}
        </p>
      ))}
    </form>
  );
}
