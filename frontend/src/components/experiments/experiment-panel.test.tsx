// @vitest-environment jsdom
// covers: console-logic
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import type { ExperimentDetail } from "@/openapi";
import { ProposalCards } from "./experiment-panel";

const decide = vi.hoisted(() => vi.fn(() => Promise.resolve({})));
vi.mock("@/client", () => ({ default: { experiments: { experimentsProposalsCreate: decide } } }));

afterEach(cleanup);

const detail = {
  id: "experiment",
  proposals: [
    {
      changes: [
        {
          after: 5,
          afterLabel: null,
          before: 3,
          beforeLabel: null,
          key: "epochs",
          node: "train",
          title: "Train",
        },
      ],
      sequence: 7,
    },
  ],
} as unknown as ExperimentDetail;

it("dismisses a denied proposal and sends the reason to the agent", async () => {
  const onDenied = vi.fn();
  render(
    <QueryClientProvider client={new QueryClient()}>
      <ProposalCards detail={detail} onDenied={onDenied} />
    </QueryClientProvider>
  );
  fireEvent.click(screen.getByRole("button", { name: "Deny" }));
  fireEvent.change(screen.getByRole("textbox", { name: "Reason for denying" }), {
    target: { value: "Keep three epochs." },
  });
  fireEvent.click(screen.getByRole("button", { name: "Deny" }));
  await waitFor(() =>
    expect(onDenied).toHaveBeenCalledWith(
      "I denied your proposed change to Train. Keep three epochs."
    )
  );
  expect(decide).toHaveBeenCalledWith({
    id: "experiment",
    proposalDecisionRequest: { apply: false },
    sequence: "7",
  });
});
