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
 *  touched is dropped: identities stay only on tokens the user picked. `caret`, where the
 *  edit ends in `after`, places an edit that the text alone leaves ambiguous, such as
 *  deleting the first of two identical mentions. */
export function editMentionRanges<T extends { start: number; end: number }>(
  before: string,
  after: string,
  ranges: T[],
  caret?: number
): T[] {
  const delta = after.length - before.length;
  const placed =
    caret !== undefined &&
    caret - delta >= 0 &&
    caret - delta <= before.length &&
    before.slice(caret - delta) === after.slice(caret);
  let end = placed ? caret - delta : before.length;
  let nextEnd = placed ? caret : after.length;
  let start = 0;
  const limit = Math.min(end, nextEnd);
  while (start < limit && before[start] === after[start]) start++;
  while (!placed && end > start && nextEnd > start && before[end - 1] === after[nextEnd - 1]) {
    end--;
    nextEnd--;
  }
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
