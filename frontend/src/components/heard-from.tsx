import { type FormEvent, useId, useState } from "react";

import { useUser } from "@clerk/clerk-react";

import { trackEvent } from "@/analytics";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { SectionCard } from "@/components/ui/section-card";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { config } from "@/config";
import { notify } from "@/lib/notify";

const SOURCES = [
  { label: "Search engine", value: "search" },
  { label: "AI assistant (ChatGPT, Claude, Perplexity)", value: "ai_assistant" },
  { label: "X or LinkedIn", value: "x_linkedin" },
  { label: "Reddit or Hacker News", value: "reddit_hn" },
  { label: "GitHub", value: "github" },
  { label: "Colleague or friend", value: "colleague" },
  { label: "Event or hackathon", value: "event" },
  { label: "Newsletter or podcast", value: "newsletter_podcast" },
  { label: "Other", value: "other" },
] as const;

type Source = (typeof SOURCES)[number]["value"];
type ClerkUser = NonNullable<ReturnType<typeof useUser>["user"]>;

const ASK_WINDOW_MS = 14 * 24 * 60 * 60 * 1000;
const MAX_ANSWER_LENGTH = 120;

function asks(user: ClerkUser | null | undefined): user is ClerkUser {
  if (!user?.createdAt) return false;
  const { heardFrom, heardFromSkippedAt } = user.unsafeMetadata;
  return Date.now() - user.createdAt.getTime() < ASK_WINDOW_MS && !heardFrom && !heardFromSkippedAt;
}

export function HeardFromCard() {
  return config.clerkReady ? <ClerkHeardFromCard /> : null;
}

function ClerkHeardFromCard() {
  const { user } = useUser();
  const id = useId();
  const [source, setSource] = useState<Source | "">("");
  const [other, setOther] = useState("");
  const [company, setCompany] = useState("");
  const [saving, setSaving] = useState(false);
  const [done, setDone] = useState(false);
  if (done || !asks(user)) return null;

  const store = async (answer: Record<string, string>) => {
    setSaving(true);
    try {
      // Clerk replaces unsafeMetadata on update, so the keys already there are sent back.
      await user.update({ unsafeMetadata: { ...user.unsafeMetadata, ...answer } });
      setDone(true);
      return true;
    } catch (err) {
      notify.error(err, "Couldn't save");
      return false;
    } finally {
      setSaving(false);
    }
  };

  const save = async (event: FormEvent) => {
    event.preventDefault();
    if (!source) return;
    const detail = source === "other" ? other.trim() : "";
    const stated = company.trim();
    const saved = await store({
      heardFrom: source,
      heardFromAt: new Date().toISOString(),
      ...(detail ? { heardFromOther: detail } : {}),
      ...(stated ? { company: stated } : {}),
    });
    if (!saved) return;
    trackEvent("heard_from_answered", {
      $set: {
        heard_from: source,
        ...(detail ? { heard_from_other: detail } : {}),
        ...(stated ? { company_stated: stated } : {}),
      },
      has_company: Boolean(stated),
      heard_from: source,
    });
  };

  return (
    <SectionCard
      className="mx-auto w-full max-w-2xl shrink-0"
      title="How did you hear about Overmind?"
    >
      <form className="grid gap-3 sm:grid-cols-2" onSubmit={(event) => void save(event)}>
        <div className="grid min-w-0 gap-2">
          <Label htmlFor={`${id}-source`}>Source</Label>
          <Select onValueChange={(value) => setSource(value as Source)} value={source}>
            <SelectTrigger className="w-full" id={`${id}-source`}>
              <SelectValue placeholder="Choose one" />
            </SelectTrigger>
            <SelectContent>
              {SOURCES.map(({ label, value }) => (
                <SelectItem key={value} value={value}>
                  {label}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        </div>
        {source === "other" ? (
          <div className="grid min-w-0 gap-2">
            <Label htmlFor={`${id}-other`}>Where</Label>
            <Input
              id={`${id}-other`}
              maxLength={MAX_ANSWER_LENGTH}
              onChange={(event) => setOther(event.target.value)}
              value={other}
            />
          </div>
        ) : null}
        <div className="grid min-w-0 gap-2">
          <Label htmlFor={`${id}-company`}>Company (optional)</Label>
          <Input
            autoComplete="organization"
            id={`${id}-company`}
            maxLength={MAX_ANSWER_LENGTH}
            onChange={(event) => setCompany(event.target.value)}
            value={company}
          />
        </div>
        <div className="flex justify-end gap-2 sm:col-span-2">
          <Button
            disabled={saving}
            onClick={() => void store({ heardFromSkippedAt: new Date().toISOString() })}
            type="button"
            variant="secondary"
          >
            Skip
          </Button>
          <Button disabled={saving || !source} type="submit">
            Save
          </Button>
        </div>
      </form>
    </SectionCard>
  );
}
