export interface MentionEntity {
  id: string;
  label: string;
  group: string;
  href: string;
}
export interface MentionRange {
  start: number;
  end: number;
  entity: MentionEntity;
}

/** The mentions that survive an edit, moved with the text around them. A mention the edit
 *  touched is dropped: identities stay only on tokens the user picked. */
export function editMentionRanges<T extends { start: number; end: number }>(
  before: string,
  after: string,
  ranges: T[]
): T[] {
  let start = 0;
  while (start < before.length && start < after.length && before[start] === after[start]) start++;
  let end = before.length;
  let nextEnd = after.length;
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

/** The text with each mention written as a markdown link to the record it names. */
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
