// @vitest-environment jsdom
// covers: console-logic
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";

import type { SourceGroup } from "@/lib/entity-mentions";
import { MentionPreview } from "./mention-preview";

afterEach(cleanup);

it("excludes agents, integrations and capabilities from previews and navigation", () => {
  const entity = (group: SourceGroup) => ({ group, href: `/${group}`, id: group, label: group });
  const chips = [entity("Agents"), entity("Integrations"), entity("Capabilities")];
  const props = { locked: false };
  const { rerender } = render(<MentionPreview {...props} entities={chips} />);
  expect(screen.queryByRole("region", { name: "Source preview" })).toBeNull();
  rerender(<MentionPreview {...props} entities={[entity("Benchmarks"), ...chips]} />);
  expect(screen.getByRole("link", { name: "Benchmarks" })).toBeDefined();
  expect(screen.queryByRole("button", { name: "Next source" })).toBeNull();
});
