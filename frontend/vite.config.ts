/// <reference types="vitest/config" />
import { fileURLToPath, URL } from "node:url";
import tailwindcss from "@tailwindcss/vite";
import { tanstackRouter } from "@tanstack/router-plugin/vite";
import viteReact from "@vitejs/plugin-react";
import { defineConfig } from "vite";

const isVitest = Boolean(process.env.VITEST);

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
    // Unbounded workers starve DOM tests on shared development and CI hosts.
    maxWorkers: 2,
    // Overrides the vitest 4 default of forks: threads cut wall time ~3–4× here
    // because import/transform dominate and share better across workers.
    pool: "threads",
    // zod v4's conditional CJS/ESM exports break vitest's default
    // externalization: the named `z` export doesn't survive interop
    // (`import { z } from "zod"` → undefined). Inlining routes zod through
    // vite's transform, as the app build already does.
    // @lobehub/ui imports @base-ui directories, which Node's ESM loader cannot resolve
    // without an index path; vite's resolver can.
    server: { deps: { inline: ["zod", "@lobehub/icons", "@lobehub/ui"] } },
    setupFiles: ["./src/test/setup.ts"],
  },
});

export default config;
