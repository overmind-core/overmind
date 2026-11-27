import tailwindcss from "@tailwindcss/vite"
import { tanstackRouter } from "@tanstack/router-plugin/vite"
import react from "@vitejs/plugin-react"
import { fileURLToPath, URL } from "node:url"
import { defineConfig } from "vite"

const collector = process.env.OTEL_URL ?? "http://127.0.0.1:4318"

const proxy = {
  "/otel.trace.v1.TraceService": {
    target: collector,
    changeOrigin: true,
  },
  "/otel.signals.v1.SignalService": {
    target: collector,
    changeOrigin: true,
  },
  "/otel.graph.v1.GraphService": {
    target: collector,
    changeOrigin: true,
  },
  "/api/controlplane": {
    target: collector,
    changeOrigin: true,
  },
}

export default defineConfig({
  plugins: [
    tanstackRouter({ target: "react", autoCodeSplitting: true }),
    react(),
    tailwindcss(),
  ],
  resolve: {
    alias: {
      "@": fileURLToPath(new URL("./src", import.meta.url)),
    },
  },
  server: { port: 5173, proxy },
  preview: { proxy },
})
