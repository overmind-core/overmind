const selfHosted = import.meta.env.VITE_SELF_HOSTED === "true";
// Vitest's mode is "test", so "not development" would still init the real project.
const enabled =
  !selfHosted && import.meta.env.MODE !== "development" && import.meta.env.MODE !== "test";

const client = enabled
  ? import("posthog-js")
      .then(({ default: posthog }) => {
        posthog.init(
          import.meta.env.VITE_PUBLIC_POSTHOG_KEY ||
            "phc_XrIVhixaz5sOqrdzpRwwqlvKXilmcy3PWPgdk0pemZa",
          {
            api_host: import.meta.env.VITE_PUBLIC_POSTHOG_HOST || "https://v.overmindlab.ai",
            defaults: "2026-01-30",
            person_profiles: "identified_only",
          }
        );
        return posthog;
      })
      // Analytics delivery must not block rendering or recursively report its own load failure.
      .catch(() => undefined)
  : undefined;

// Browsers mask cross-origin errors as "Script error.", ResizeObserver loop notices are benign,
// and wallet extensions inject scripts that throw on window.ethereum. None has an actionable frame.
const IGNORED_WINDOW_ERRORS = [/^Script error\.?$/, /ResizeObserver loop/, /window\.ethereum/];

if (enabled && typeof window !== "undefined") {
  window.addEventListener("error", (event) => {
    const text = `${event.message} ${event.error instanceof Error ? event.error.message : ""}`;
    if (IGNORED_WINDOW_ERRORS.some((pattern) => pattern.test(text.trim()))) return;
    void client?.then((posthog) =>
      posthog?.captureException(event.error ?? new Error(String(event.message)))
    );
  });
  window.addEventListener("unhandledrejection", (event) => {
    const reason = event.reason instanceof Error ? event.reason : new Error(String(event.reason));
    void client?.then((posthog) => posthog?.captureException(reason));
  });
}

/** Matches a coding agent's read of setup.md to the prompt it came from. No events, no ref. */
export const newSetupRef = () => (enabled ? crypto.randomUUID().slice(0, 8) : undefined);

export const trackEvent = (event: string, properties?: Record<string, any>) => {
  void client?.then((posthog) => posthog?.capture(event, properties));
};

export const identifyUser = ({
  userId,
  clerkUserId,
  email,
  name,
}: Partial<{ userId: string; clerkUserId: string; email: string; name: string }>) => {
  if (userId && clerkUserId) {
    const properties: Record<string, string> = { clerkUserId };
    if (email) properties.email = email;
    if (name) properties.name = name;
    void client?.then((posthog) => posthog?.identify(userId, properties));
  }
};

export const resetUser = () => {
  void client?.then((posthog) => posthog?.reset());
};
