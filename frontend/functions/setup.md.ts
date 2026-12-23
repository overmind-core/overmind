// Coding agents read /setup.md without running JavaScript, so posthog-js never sees them.
// The file name is the route: Cloudflare Pages runs this for /setup.md alone.
const CAPTURE_URL = "https://v.overmindlab.ai/i/v0/e/";
const POSTHOG_KEY = "phc_XrIVhixaz5sOqrdzpRwwqlvKXilmcy3PWPgdk0pemZa";
// Staging and preview deployments run this file too.
const PRODUCTION_HOST = "console.overmindlab.ai";

type Context = {
  next: () => Promise<Response>;
  request: Request & { cf?: { city?: string; country?: string; region?: string } };
  waitUntil: (promise: Promise<unknown>) => void;
};

export const onRequestGet = ({ next, request, waitUntil }: Context): Promise<Response> => {
  const url = new URL(request.url);
  if (url.hostname === PRODUCTION_HOST) {
    waitUntil(
      fetch(CAPTURE_URL, {
        body: JSON.stringify({
          api_key: POSTHOG_KEY,
          distinct_id: crypto.randomUUID(),
          event: "setup_guide_fetched",
          properties: {
            $current_url: request.url,
            // The request to PostHog comes from Cloudflare, so its own lookup would place every reader there.
            $geoip_disable: true,
            $process_person_profile: false,
            $raw_user_agent: request.headers.get("user-agent"),
            $referrer: request.headers.get("referer"),
            city: request.cf?.city,
            country: request.cf?.country,
            region: request.cf?.region,
            // The Console puts a ref in each prompt it hands out and in that prompt's copy event.
            setup_ref: url.searchParams.get("ref") ?? undefined,
          },
        }),
        headers: { "Content-Type": "application/json" },
        method: "POST",
        signal: AbortSignal.timeout(3_000),
      }).catch(() => undefined)
    );
  }
  return next();
};
