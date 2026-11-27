# syntax=docker/dockerfile:1
# Build context is the repository root (parent of pkg/), so this image can
# compile the shared UI and the Go server together. Leave VITE_OTEL_URL unset:
# the bundle uses window.location.origin (same origin as this server).

FROM oven/bun:1 AS ui-builder
WORKDIR /app/packages/ui
COPY packages/ui/package.json packages/ui/bun.lock ./
RUN bun install --frozen-lockfile
COPY packages/ui/ ./
RUN bun run build

FROM golang:1.27.4-bookworm AS build
WORKDIR /src
COPY pkg/go.mod pkg/go.sum ./
COPY pkg/ ./
RUN CGO_ENABLED=0 go build -o /out/server ./server/cmd/server

FROM debian:bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates \
    && rm -rf /var/lib/apt/lists/*
COPY --from=build /out/server /usr/local/bin/server
COPY --from=ui-builder /app/packages/ui/dist /app/ui/dist
RUN mkdir -p /data
ENV OTEL_LISTEN_ADDR=0.0.0.0:8080 \
    DATA_DIR=/data \
    STATIC_DIR=/app/ui/dist \
    EVALS_MODEL=openai/gpt-5-mini \
    EVALS_INTERVAL_SECS=60 \
    EVALS_MAX_PER_TICK=2
EXPOSE 8080
CMD ["/usr/local/bin/server"]
