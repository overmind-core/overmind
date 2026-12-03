.PHONY: proto rust test-backend rust-prod ui go test-rust test-go

# UI proxies API calls here. Dev Rust listens on 4318; prod Rust and Go listen on 8080.
OTEL_URL ?= http://127.0.0.1:4318

# Tuning matches fly.toml. Paths are local stand-ins for the Fly volume and image.
PROD_ENV = \
	OTEL_LISTEN_ADDR=0.0.0.0:8080 \
	DATA_DIR=$(CURDIR)/data \
	PROJECT_DB_MEMORY_LIMIT=1536MB \
	PROJECT_POOL_MAX_OPEN=2 \
	DUCKDB_MAX_TEMP_SIZE=6GB \
	DUCKDB_THREADS=2 \
	DUCKDB_READ_POOL_SIZE=2 \
	DUCKDB_ALLOCATOR_FLUSH_THRESHOLD=16MB \
	DUCKDB_CHECKPOINT_THRESHOLD=16MB \
	OTEL_MAX_CONCURRENT_READS=2 \
	OTEL_READ_CACHE_TTL_MS=3000 \
	OTEL_INGEST_BUFFERED=1 \
	OTEL_INGEST_QUEUE_CAP=4096 \
	OTEL_INGEST_FLUSH_MS=100 \
	OTEL_INGEST_MAX_BATCH_SPANS=1000 \
	SIGNALS_SPAN_LIMIT=10000 \
	GRAPH_SPAN_LIMIT=10000 \
	SIGNALS_INTERVAL_SECS=30 \
	GRAPH_INTERVAL_SECS=30 \
	EVALS_MODEL=openai/gpt-5-mini \
	EVALS_INTERVAL_SECS=60 \
	EVALS_MAX_PER_TICK=2

proto:
	buf lint && buf generate

# Rust server, dev defaults (0.0.0.0:4318). The workspace Cargo.toml is at the repo root.
rust:
	cargo run --manifest-path $(CURDIR)/../Cargo.toml -p server

# Rust server crate.
test-backend:
	cargo test --manifest-path $(CURDIR)/../Cargo.toml -p server

# Rust server with the production limits from fly.toml. Serves ui/dist when it exists.
rust-prod:
	mkdir -p data
	$(PROD_ENV) cargo run --manifest-path $(CURDIR)/../Cargo.toml -p server

ui:
	cd ui && OTEL_URL=$(OTEL_URL) bun run dev

# Go server (0.0.0.0:8080). Point the UI at it with: make ui OTEL_URL=http://127.0.0.1:8080
go:
	cd pkg && go run ./server/cmd/server

# Rust workspace.
test-rust:
	cargo test --manifest-path $(CURDIR)/../Cargo.toml --workspace

test-go:
	cd pkg && go test ./...
