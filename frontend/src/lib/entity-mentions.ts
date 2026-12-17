export const sourceGroups = [
  "Agents",
  "Datasets",
  "Integrations",
  "Capabilities",
  "Benchmarks",
  "Evaluations",
  "Training runs",
  "Deployed models",
] as const;
export type SourceGroup = (typeof sourceGroups)[number];

export interface MentionEntity {
  id: string;
  label: string;
  group: SourceGroup;
  description?: string;
  href: string;
  icon?: string;
  source?: string;
  model?: string;
  status?: string;
  enabled?: boolean;
}
export interface MentionRange {
  automatic?: boolean;
  start: number;
  end: number;
  entity: MentionEntity;
}

export type MentionChoice = { start: number; end: number; options: MentionEntity[] };

// Match against the original draft so typing never moves the caret or alters undo history.
export function matchMentions(
  text: string,
  entities: MentionEntity[],
  explicit: MentionRange[],
  ignored: MentionRange[] = []
) {
  const occupied: { start: number; end: number }[] = [...explicit, ...ignored];
  for (const m of text.matchAll(/`[^`]*`?|(?:https?:\/\/|www\.|[\w.+-]+@)\S+|(?:^|\s)[@/]\S*/gi)) {
    const start = m.index ?? 0;
    occupied.push({ end: start + m[0].length, start });
  }
  const lower = text.toLowerCase();
  const names = new Map<string, MentionEntity[]>();
  for (const entity of entities) {
    const key = entity.label.trim().toLowerCase();
    if (!key || !lower.includes(key)) continue;
    const options = names.get(key) ?? [];
    if (!options.some((item) => item.href === entity.href)) options.push(entity);
    names.set(key, options);
  }
  const matches: MentionChoice[] = [];
  for (const [name, options] of names) {
    let from = 0;
    while (from < text.length) {
      const start = lower.indexOf(name, from);
      if (start < 0) break;
      const end = start + name.length;
      from = end;
      if (
        /[\p{L}\p{N}_@/.-]/u.test(text[start - 1] ?? "") ||
        /^[\p{L}\p{N}_@/-]|^\.[\p{L}\p{N}]/u.test(text.slice(end))
      )
        continue;
      if (occupied.some((range) => range.start < end && range.end > start)) continue;
      matches.push({ end, options, start });
    }
  }
  const ranges = [...explicit];
  let choice: MentionChoice | undefined;
  let cursor = 0;
  for (const match of matches.sort((a, b) => a.start - b.start || b.end - a.end)) {
    if (match.start < cursor) continue;
    if (match.options.length === 1)
      ranges.push({
        automatic: true,
        end: match.end,
        entity: match.options[0],
        start: match.start,
      });
    else choice ??= match;
    cursor = match.end;
  }
  return { choice, ranges: ranges.sort((a, b) => a.start - b.start) };
}

export function editMentionRanges<T extends { start: number; end: number }>(
  before: string,
  after: string,
  ranges: T[]
): T[] {
  let start = 0;
  while (start < before.length && start < after.length && before[start] === after[start]) start++;
  let end = before.length,
    nextEnd = after.length;
  while (end > start && nextEnd > start && before[end - 1] === after[nextEnd - 1]) {
    end--;
    nextEnd--;
  }
  const delta = after.length - before.length;
  return ranges.flatMap((range) =>
    range.end <= start
      ? [range]
      : range.start >= end
        ? [{ ...range, end: range.end + delta, start: range.start + delta }]
        : []
  );
}

export function serializeMentions(
  text: string,
  ranges: { start: number; end: number; entity: { href: string } }[]
): string {
  let result = text;
  for (const range of [...ranges].sort((a, b) => b.start - a.start)) {
    const label = text.slice(range.start, range.end).replace(/[\\[\]]/g, "\\$&");
    result = `${result.slice(0, range.start)}[${label}](${range.entity.href})${result.slice(range.end)}`;
  }
  return result;
}
