const apiUrl = import.meta.env.VITE_API_BASE_URL ?? "http://localhost:8000";

const clerkPk = import.meta.env.VITE_CLERK_PUBLISHABLE_KEY ?? "";

const sdkEditablePath = import.meta.env.VITE_SDK_EDITABLE_PATH ?? "";

// Empty keeps ConnectRPC on this origin. Vite proxies `/api.v1.` to the collector in dev.
const otelRpcUrl = import.meta.env.VITE_OTEL_RPC_URL ?? "";

// Self-hosted Console: blank publishable key + VITE_SELF_HOSTED=true skips Clerk.
export const config = {
  apiUrl,
  clerkPk,
  clerkReady: Boolean(clerkPk) && import.meta.env.VITE_SELF_HOSTED !== "true",
  otelRpcUrl,
  sdkEditablePath,
};
