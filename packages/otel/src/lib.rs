use std::sync::Arc;

use axum::{Router, extract::DefaultBodyLimit, routing::post};
use tower_http::cors::CorsLayer;

pub mod cache;
pub mod codec;
pub mod ingest;
pub mod otlp;
pub mod service;
pub mod store;

pub use cache::{ReadCache, max_concurrent_reads_from_env, read_cache_ttl_from_env};

pub use ingest::{IngestBatch, IngestConfig, IngestFlusher, IngestQueue};
pub use store::{PgMigrationState, Store};
pub use trace_types::{
    LogEntry, MetricPoint, SpanEventRecord, SpanRecord, SpanSource, SpanUsage, UsageTotals,
    semconv, usage,
};

pub mod pb {
    pub mod messages {
        pub mod api {
            pub mod v1 {
                include!(concat!(env!("OUT_DIR"), "/buffa/api.v1.mod.rs"));
            }
        }
    }
    include!(concat!(env!("OUT_DIR"), "/connect/api.v1.mod.rs"));
    pub use messages::api::v1::*;
}

const MAX_BODY_BYTES: usize = 32 * 1024 * 1024;

pub fn router(store: Store) -> Router {
    Router::new()
        .route("/api/v1/traces", post(ingest::traces))
        .route("/v1/traces", post(ingest::traces))
        .route("/api/v1/metrics", post(ingest::metrics))
        .route("/v1/metrics", post(ingest::metrics))
        .route("/api/v1/logs", post(ingest::logs))
        .route("/v1/logs", post(ingest::logs))
        .layer(DefaultBodyLimit::max(MAX_BODY_BYTES))
        .with_state(store.clone())
        .fallback_service(
            connectrpc::Router::new()
                .add_service(Arc::new(service::TraceServer::new(store)))
                .with_route_limits(
                    "/api.v1.TraceService/PublishTraceImport",
                    connectrpc::Limits::default()
                        .with_max_request_body_size(32 * 1024 * 1024)
                        .with_max_message_size(32 * 1024 * 1024),
                )
                .into_axum_service(),
        )
        .layer(CorsLayer::permissive())
}

pub fn router_buffered(store: Store, queue: IngestQueue) -> Router {
    Router::new()
        .route("/api/v1/traces", post(ingest::traces_buffered))
        .route("/v1/traces", post(ingest::traces_buffered))
        .route("/api/v1/metrics", post(ingest::metrics_buffered))
        .route("/v1/metrics", post(ingest::metrics_buffered))
        .route("/api/v1/logs", post(ingest::logs_buffered))
        .route("/v1/logs", post(ingest::logs_buffered))
        .layer(DefaultBodyLimit::max(MAX_BODY_BYTES))
        .with_state(queue)
        .fallback_service(
            connectrpc::Router::new()
                .add_service(Arc::new(service::TraceServer::new(store)))
                .with_route_limits(
                    "/api.v1.TraceService/PublishTraceImport",
                    connectrpc::Limits::default()
                        .with_max_request_body_size(32 * 1024 * 1024)
                        .with_max_message_size(32 * 1024 * 1024),
                )
                .into_axum_service(),
        )
        .layer(CorsLayer::permissive())
}
