# syntax=docker/dockerfile:1
# Build the Rust server against DuckDB's own shared library.
# Context is the repo root: docker build -f collector/Dockerfile .
# The Console calls this process over ConnectRPC.
FROM rust:1-bookworm AS rust-builder
COPY --from=bufbuild/buf:1 /usr/local/bin/buf /usr/local/bin/buf
ARG TARGETARCH
COPY scripts/install_duckdb.sh /tmp/install_duckdb.sh
RUN bash /tmp/install_duckdb.sh "$TARGETARCH" \
    && cp /opt/duckdb/libduckdb.so /usr/local/lib/libduckdb.so \
    && ldconfig
WORKDIR /app
ENV DUCKDB_LIB_DIR=/opt/duckdb \
    DUCKDB_INCLUDE_DIR=/opt/duckdb
# Third-party crates are most of the build and change only with the lockfile, so they compile
# in their own layer, against empty workspace crates.
COPY Cargo.toml Cargo.lock ./
COPY --parents packages/*/Cargo.toml ./
RUN for package in packages/*/; do \
      mkdir "$package/src" && touch "$package/src/lib.rs" \
      && echo 'fn main() {}' > "$package/build.rs" || exit 1; \
    done \
    && echo 'fn main() {}' > packages/server/src/main.rs \
    && cargo build --release --locked -p server \
    && cargo clean --release $(for package in packages/*/; do echo "-p $(basename "$package")"; done) \
    && rm -r packages
COPY buf.yaml ./
COPY api/ ./api/
COPY packages/ ./packages/
# The checks and the runner that isolates them are compiled into the server.
COPY overbae/innermind/checks/ ./overbae/innermind/checks/
RUN cargo build --release -p server \
    && cp /app/target/release/server /app/server-bin

# Official Caddy release binaries are static, so the alpine image's binary runs on glibc.
FROM caddy:2-alpine AS caddy-bin

# Stage 3: Lean runtime image. One image runs both `server` and the Caddy sidecar. Python runs
# the checks that users write; its version matches the backend, which validates them.
FROM python:3.13-slim-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    libstdc++6 \
    && rm -rf /var/lib/apt/lists/*
COPY --from=rust-builder /opt/duckdb/libduckdb.so /usr/local/lib/libduckdb.so
COPY --from=rust-builder /root/.duckdb/extensions /usr/local/lib/duckdb-extensions
ENV DUCKDB_EXTENSION_DIRECTORY=/usr/local/lib/duckdb-extensions
RUN ldconfig
COPY --from=rust-builder /app/server-bin /usr/local/bin/server
COPY --from=caddy-bin /usr/bin/caddy /usr/bin/caddy
COPY collector/Caddyfile /etc/caddy/Caddyfile
RUN caddy version && mkdir -p /data
EXPOSE 8080
CMD ["/usr/local/bin/server"]
