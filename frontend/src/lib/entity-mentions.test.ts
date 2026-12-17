// covers: console-logic
import { describe, expect, it } from "vitest";

import {
  editMentionRanges,
  type MentionRange,
  matchMentions,
  serializeMentions,
} from "./entity-mentions";

const range: MentionRange = {
  end: 9,
  entity: { group: "Datasets", href: "/datasets/one?projectId=project", id: "one", label: "data" },
  start: 4,
};
describe("entity mention identities", () => {
  it("preserves identity when surrounding text changes and drops edited tokens", () => {
    expect(editMentionRanges("Use @data now", "Please use @data now", [range])[0]).toMatchObject({
      end: 16,
      entity: range.entity,
      start: 11,
    });
    expect(editMentionRanges("Use @data now", "Use @date now", [range])).toEqual([]);
    expect(editMentionRanges("Use @data now", "Use @data later", [range])).toEqual([range]);
  });
  it("serializes selected identities, including duplicate names, without guessing typed mentions", () => {
    const other = {
      ...range,
      end: 15,
      entity: { ...range.entity, href: "/datasets/two?projectId=project", id: "two" },
      start: 10,
    };
    expect(serializeMentions("Use @data @data @data", [range, other])).toBe(
      "Use [@data](/datasets/one?projectId=project) [@data](/datasets/two?projectId=project) @data"
    );
  });
});

describe("automatic source links", () => {
  const asset = { ...range.entity, label: "Titanic" };
  const longer = { ...asset, href: "/datasets/two", id: "two", label: "Titanic survival" };
  it("links complete names, preferring the longest match and keeping typed case", () => {
    const text = "Compare TITANIC survival and Titanic.";
    expect(serializeMentions(text, matchMentions(text, [asset, longer], []).ranges)).toBe(
      "Compare [TITANIC survival](/datasets/two) and [Titanic](/datasets/one?projectId=project)."
    );
  });
  it("leaves ambiguous names, partial words, explicit searches, URLs and code alone", () => {
    const result = matchMentions("Titanic", [asset, { ...longer, label: "TITANIC" }], []);
    expect(result.ranges).toEqual([]);
    expect(result.choice?.options.map((item) => item.id)).toEqual(["one", "two"]);
    expect(
      matchMentions(
        "Titanics @Titanic Titanic.csv pre-Titanic https://site/Titanic `Titanic` Titanic@example.org",
        [asset],
        []
      ).ranges
    ).toEqual([]);
  });
  it("keeps an unlinked name plain through surrounding edits", () => {
    const [found] = matchMentions("Titanic", [asset], []).ranges;
    const shifted = editMentionRanges("Titanic", "Use Titanic", [found]);
    const ignored = editMentionRanges("Use Titanic", "Use Titanic today", shifted);
    expect(matchMentions("Use Titanic today", [asset], [], ignored).ranges).toEqual([]);
  });
  it("protects explicitly selected names from nested links", () => {
    const explicit = { end: 17, entity: longer, start: 0 };
    expect(
      matchMentions("@Titanic survival", [asset, { ...asset, label: "survival" }], [explicit])
        .ranges
    ).toEqual([explicit]);
  });
});
