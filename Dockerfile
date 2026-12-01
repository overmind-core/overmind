# syntax=docker/dockerfile:1
# Stage 1: Build React UI with Bun
FROM oven/bun:1 AS ui-builder
WORKDIR /app/ui
COPY ui/package.json ui/bun.lock ./
RUN bun install --frozen-lockfile
COPY ui/ ./
RUN bun run build

# Stage 2: Build unified Rust server binary against official prebuilt DuckDB v2.0.0
FROM rust:1-bookworm AS rust-builder
COPY --from=bufbuild/buf:1 /usr/local/bin/buf /usr/local/bin/buf
RUN apt-get update && apt-get install -y --no-install-recommends \
    protobuf-compiler \
    cmake \
    g++ \
    pkg-config \
    libssl-dev \
    ca-certificates \
    curl \
    && rm -rf /var/lib/apt/lists/*
RUN mkdir -p /opt/duckdb \
    && curl -fsSL https://install.duckdb.org/v2.0.0/duckdb-shared-libs-linux-amd64.tar.gz \
       | tar -xzf - -C /opt/duckdb \
    && cp /opt/duckdb/libduckdb.so /usr/local/lib/libduckdb.so \
    && ldconfig
WORKDIR /app
COPY Cargo.toml Cargo.lock buf.yaml buf.lock ./
COPY api/ ./api/
COPY build/ ./build/
COPY packages/ ./packages/
ENV DUCKDB_LIB_DIR=/opt/duckdb \
    DUCKDB_INCLUDE_DIR=/opt/duckdb
RUN --mount=type=cache,target=/usr/local/cargo/registry \
    --mount=type=cache,target=/app/target \
    cargo build --release --no-default-features -p server \
    && cp /app/target/release/server /app/server-bin

# Stage 3: Lean runtime image
FROM debian:bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    libstdc++6 \
    && rm -rf /var/lib/apt/lists/*
COPY --from=rust-builder /opt/duckdb/libduckdb.so /usr/local/lib/libduckdb.so
RUN ldconfig
COPY --from=rust-builder /app/server-bin /usr/local/bin/server
COPY --from=ui-builder /app/ui/dist /app/ui/dist
RUN mkdir -p /data
EXPOSE 8080
CMD ["/usr/local/bin/server"]
