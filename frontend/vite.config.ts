/// <reference types="vitest/config" />
import { fileURLToPath, URL } from "node:url";
import tailwindcss from "@tailwindcss/vite";
import { tanstackRouter } from "@tanstack/router-plugin/vite";
import viteReact from "@vitejs/plugin-react";
import { defineConfig } from "vite";
import { configDefaults } from "vitest/config";

const isVitest = Boolean(process.env.VITEST);

// A VM context's window.location cannot be redefined, and these tests replace it.
const REPLACES_LOCATION = ["src/auth-redirect.test.tsx", "src/lib/auth-load-recovery.test.ts"];

// A VM context replaces the jsdom start that a plain thread pays for every file. Bun has no VM contexts for jsdom.
const pool = process.versions.bun ? "threads" : "vmThreads";

const config = defineConfig({
  optimizeDeps: {
    // Icon and syntax catalogues ship ESM; prebundling every language exceeds
    // the local dev container memory budget.
    exclude: ["@lobehub/icons", "@streamdown/code", "shiki"],
    // Recharts uses CommonJS compatibility subpaths that need conversion.
    include: ["es-toolkit", "recharts"],
  },
  plugins: [
    // Tailwind + route codegen are build/dev-only; under vitest they inflate
    // transform time without helping unit tests.
    ...(!isVitest
      ? [
          tailwindcss(),
          tanstackRouter({
            autoCodeSplitting: true,
            generatedRouteTree: "./src/routeTree.gen.ts",
            routesDirectory: "./src/routes",
            target: "react",
          }),
        ]
      : []),
    viteReact(),
  ],
  publicDir: "public",
  resolve: {
    alias: {
      "@": fileURLToPath(new URL("./src", import.meta.url)),
    },
    tsconfigPaths: true,
  },
  server: {
    proxy: {
      "/api.v1.": {
        changeOrigin: true,
        target: process.env.OTEL_URL ?? "http://127.0.0.1:4318",
      },
    },
  },
  test: {
    maxWorkers: 4,
    projects: [
      { extends: true, test: { exclude: [...configDefaults.exclude, ...REPLACES_LOCATION], pool } },
      { extends: true, test: { include: REPLACES_LOCATION, name: "threads", pool: "threads" } },
    ],
    // zod v4's conditional CJS/ESM exports break vitest's default
    // externalization: the named `z` export doesn't survive interop
    // (`import { z } from "zod"` → undefined). Inlining routes zod through
    // vite's transform, as the app build already does.
    // @lobehub/ui imports @base-ui directories, which Node's ESM loader cannot resolve
    // without an index path; vite's resolver can.
    server: { deps: { inline: ["zod", "@lobehub/icons", "@lobehub/ui"] } },
    setupFiles: ["./src/test/setup.ts"],
    // Graph layout and large tables take seconds of CPU on a shared runner.
    testTimeout: 15_000,
  },
});

export default config;
