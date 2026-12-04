// @vitest-environment jsdom
// covers: console-logic
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

const billing = vi.hoisted(() => ({ account: vi.fn(), confirm: vi.fn(), me: vi.fn() }));
vi.mock("@/client", () => ({
  default: {
    auth: { authMeRetrieve: billing.me },
    billing: {
      billingAccountRetrieve: billing.account,
      billingTopupConfirmCreate: billing.confirm,
    },
  },
}));

import {
  billingAccountQueryKey,
  useBillingAccount,
  useConfirmTopUp,
  useCredits,
} from "./use-billing-account";

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

it("keeps the confirmed balance when an older account read lands after it", async () => {
  let landStale: (value: unknown) => void = () => {};
  billing.account.mockReturnValueOnce(
    new Promise((resolve) => {
      landStale = resolve;
    })
  );
  const confirmed = { creditsUsd: "75.0000" };
  billing.confirm.mockResolvedValue({ account: confirmed, paid: true });
  const client = new QueryClient();
  const { result } = renderHook(
    () => ({ account: useBillingAccount(), confirm: useConfirmTopUp() }),
    {
      wrapper: ({ children }) => (
        <QueryClientProvider client={client}>{children}</QueryClientProvider>
      ),
    }
  );
  await waitFor(() => expect(billing.account).toHaveBeenCalledOnce());

  await act(() => result.current.confirm.mutateAsync("cs_test_paid"));
  await act(async () => landStale({ creditsUsd: "50.0000" }));

  expect(client.getQueryData(billingAccountQueryKey)).toEqual(confirmed);
});

it("shows a negative balance as it is and closes the start gate", async () => {
  billing.me.mockResolvedValue({ billingEnabled: true });
  billing.account.mockResolvedValue({ creditsUsd: "-12.5000" });
  const client = new QueryClient();
  const { result } = renderHook(() => useCredits(), {
    wrapper: ({ children }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    ),
  });
  await waitFor(() => expect(result.current.balanceUsd).toBe(-12.5));
  await waitFor(() => expect(result.current.hasCredits).toBe(false));
});
