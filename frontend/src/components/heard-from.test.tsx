// @vitest-environment jsdom
// covers: console-logic
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

type FakeUser = {
  createdAt: Date;
  unsafeMetadata: Record<string, unknown>;
  update: ReturnType<typeof vi.fn>;
};

const clerk = vi.hoisted(() => ({ user: null as FakeUser | null }));
const capture = vi.hoisted(() => vi.fn());

vi.mock("@clerk/clerk-react", () => ({
  useUser: () => ({ isLoaded: true, isSignedIn: clerk.user !== null, user: clerk.user }),
}));
vi.mock("posthog-js", () => ({
  default: { capture, captureException: vi.fn(), init: vi.fn() },
}));

// jsdom has no scrollIntoView, and Radix Select calls it when the list opens.
Element.prototype.scrollIntoView = () => {};

const DAY_MS = 24 * 60 * 60 * 1000;
const ISO_TIMESTAMP = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$/;
const QUESTION = "How did you hear about Overmind?";

function account(ageDays: number, unsafeMetadata: Record<string, unknown> = {}) {
  const user: FakeUser = {
    createdAt: new Date(Date.now() - ageDays * DAY_MS),
    unsafeMetadata,
    update: vi.fn(async (params: { unsafeMetadata: Record<string, unknown> }) => {
      user.unsafeMetadata = params.unsafeMetadata;
      return user;
    }),
  };
  clerk.user = user;
  return user;
}

async function mount({ selfHosted = false } = {}) {
  vi.stubEnv("VITE_SELF_HOSTED", String(selfHosted));
  vi.stubEnv("VITE_CLERK_PUBLISHABLE_KEY", selfHosted ? "" : "pk_test_heard_from");
  vi.stubEnv("MODE", "production");
  vi.resetModules();
  const { HeardFromCard } = await import("@/components/heard-from");
  render(<HeardFromCard />);
}

function choose(label: string) {
  fireEvent.keyDown(screen.getByRole("combobox", { name: "Source" }), { key: "ArrowDown" });
  fireEvent.click(screen.getByRole("option", { name: label }));
}

// Only Date is faked, so the 14-day edge is exact and waitFor still polls.
beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date("2026-12-01T12:00:00.000Z"));
});

afterEach(() => {
  vi.useRealTimers();
  cleanup();
  vi.unstubAllEnvs();
  capture.mockClear();
  clerk.user = null;
});

it("stores the answer beside the account's existing metadata and reports it", async () => {
  const user = account(2, { agentFeedback: true });
  await mount();

  expect(screen.getByRole("button", { name: "Save" })).toHaveProperty("disabled", true);
  choose("Other");
  fireEvent.change(screen.getByLabelText("Where"), { target: { value: " A meetup talk " } });
  fireEvent.change(screen.getByLabelText("Company (optional)"), {
    target: { value: "Example Labs" },
  });
  fireEvent.click(screen.getByRole("button", { name: "Save" }));

  await waitFor(() => expect(screen.queryByText(QUESTION)).toBeNull());
  expect(user.update).toHaveBeenCalledExactlyOnceWith({
    unsafeMetadata: {
      agentFeedback: true,
      company: "Example Labs",
      heardFrom: "other",
      heardFromAt: expect.stringMatching(ISO_TIMESTAMP),
      heardFromOther: "A meetup talk",
    },
  });
  await vi.dynamicImportSettled();
  expect(capture).toHaveBeenCalledWith("heard_from_answered", {
    $set: {
      company_stated: "Example Labs",
      heard_from: "other",
      heard_from_other: "A meetup talk",
    },
    has_company: true,
    heard_from: "other",
  });
});

it("drops the free text once another source is picked and the company is left blank", async () => {
  const user = account(14 - 1 / (24 * 60), { agentFeedback: false });
  await mount();

  choose("Other");
  fireEvent.change(screen.getByLabelText("Where"), { target: { value: "A friend" } });
  choose("GitHub");
  expect(screen.queryByLabelText("Where")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Save" }));

  await waitFor(() => expect(screen.queryByText(QUESTION)).toBeNull());
  expect(user.update).toHaveBeenCalledExactlyOnceWith({
    unsafeMetadata: {
      agentFeedback: false,
      heardFrom: "github",
      heardFromAt: expect.stringMatching(ISO_TIMESTAMP),
    },
  });
  await vi.dynamicImportSettled();
  expect(capture).toHaveBeenCalledWith("heard_from_answered", {
    $set: { heard_from: "github" },
    has_company: false,
    heard_from: "github",
  });
});

it("records a skip and sends no answer event", async () => {
  const user = account(0, { agentFeedback: true });
  await mount();

  fireEvent.click(screen.getByRole("button", { name: "Skip" }));

  await waitFor(() => expect(screen.queryByText(QUESTION)).toBeNull());
  expect(user.update).toHaveBeenCalledExactlyOnceWith({
    unsafeMetadata: {
      agentFeedback: true,
      heardFromSkippedAt: expect.stringMatching(ISO_TIMESTAMP),
    },
  });
  await vi.dynamicImportSettled();
  expect(capture).not.toHaveBeenCalledWith("heard_from_answered", expect.anything());
});

it("keeps the card when Clerk refuses the update", async () => {
  const user = account(1);
  user.update.mockRejectedValueOnce(new Error("Clerk is unavailable"));
  await mount();

  fireEvent.click(screen.getByRole("button", { name: "Skip" }));

  await waitFor(() =>
    expect(screen.getByRole("button", { name: "Skip" })).toHaveProperty("disabled", false)
  );
  expect(screen.getByText(QUESTION)).toBeTruthy();
});

it.each([
  ["an account 14 days old", () => account(14)],
  ["an account that answered", () => account(1, { heardFrom: "github" })],
  ["an account that skipped", () => account(1, { heardFromSkippedAt: "2026-11-30T09:00:00.000Z" })],
  ["a visitor with no Clerk account", () => undefined],
])("stays hidden for %s", async (_, given) => {
  given();
  await mount();
  expect(screen.queryByText(QUESTION)).toBeNull();
});

it("stays hidden on a self-hosted Console", async () => {
  account(1);
  await mount({ selfHosted: true });
  expect(screen.queryByText(QUESTION)).toBeNull();
});
