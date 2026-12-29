//! Receiving OTLP. An export is kept in the inbox before its sender gets an answer.

use std::{
    io::Write,
    sync::{
        Arc,
        atomic::{AtomicI64, Ordering},
    },
    time::{SystemTime, UNIX_EPOCH},
};

use anyhow::Result;
use axum::{
    http::{HeaderMap, HeaderName, HeaderValue, StatusCode, header},
    response::{IntoResponse, Response},
};
use bytes::Bytes;
use controlplane::{Inbox, Kind};
use flate2::{Compression, read::GzDecoder, write::GzEncoder};
use opentelemetry_proto::tonic::{
    collector::{
        logs::v1::{ExportLogsServiceRequest, ExportLogsServiceResponse},
        metrics::v1::{ExportMetricsServiceRequest, ExportMetricsServiceResponse},
        trace::v1::{ExportTraceServiceRequest, ExportTraceServiceResponse},
    },
    logs::v1::ResourceLogs,
    metrics::v1::{Metric, ResourceMetrics, metric::Data},
    resource::v1::Resource,
    trace::v1::ResourceSpans,
};
use otel::codec::{self, Format};
use prost::Message;
use serde::{Serialize, de::DeserializeOwned};
use tokio::sync::Notify;
use uuid::Uuid;

/// Names an export. A read that sends it back as [`AFTER`] waits until the export is loaded.
pub const RECEIPT: HeaderName = HeaderName::from_static("x-overmind-receipt");
pub const AFTER: HeaderName = HeaderName::from_static("x-overmind-after");
/// An export with more text than this is refused, once every item has the attributes of its
/// resource. It would take all the memory of the collector that loads it.
const LARGEST_BYTES: usize = 256 * 1024 * 1024;
/// With this much waiting to be loaded, senders are asked to come back later.
const FULL_BYTES: i64 = 4 * 1024 * 1024 * 1024;

/// The way into the telemetry store for everything that a request or a worker writes.
#[derive(Clone)]
pub struct Intake {
    pub inbox: Inbox,
    /// Tells the loader of this process that there is something to load.
    pub arrived: Arc<Notify>,
    /// The size of what waits, as the loader last saw it.
    pub waiting: Arc<AtomicI64>,
}

impl Intake {
    pub fn new(inbox: Inbox) -> Self {
        Self { inbox, arrived: Arc::default(), waiting: Arc::default() }
    }

    /// Keeps `body` and returns its receipt.
    pub async fn put(&self, project: Uuid, kind: Kind, body: Vec<u8>) -> Result<i64> {
        let bytes = body.len();
        self.keep(project, kind, body, bytes).await
    }

    async fn keep(&self, project: Uuid, kind: Kind, body: Vec<u8>, bytes: usize) -> Result<i64> {
        let packed = tokio::task::spawn_blocking(move || pack(&body)).await??;
        let receipt = self.inbox.put(project, kind, &packed, bytes, now_ms()).await?;
        self.arrived.notify_one();
        Ok(receipt)
    }

    pub async fn traces(&self, project: Uuid, headers: HeaderMap, body: Bytes) -> Response {
        type Request = ExportTraceServiceRequest;
        self.export::<Request, ExportTraceServiceResponse>(project, Kind::Traces, headers, body)
            .await
    }

    pub async fn metrics(&self, project: Uuid, headers: HeaderMap, body: Bytes) -> Response {
        type Request = ExportMetricsServiceRequest;
        self.export::<Request, ExportMetricsServiceResponse>(project, Kind::Metrics, headers, body)
            .await
    }

    pub async fn logs(&self, project: Uuid, headers: HeaderMap, body: Bytes) -> Response {
        type Request = ExportLogsServiceRequest;
        self.export::<Request, ExportLogsServiceResponse>(project, Kind::Logs, headers, body).await
    }

    async fn export<Request, Answer>(
        &self,
        project: Uuid,
        kind: Kind,
        headers: HeaderMap,
        body: Bytes,
    ) -> Response
    where
        Request: Export + Default + DeserializeOwned + Send + 'static,
        Answer: prost::Message + Default + Serialize,
    {
        let Some(format) = Format::from_headers(&headers, &["application/x-protobuf"]) else {
            return (
                StatusCode::UNSUPPORTED_MEDIA_TYPE,
                "content-type must be application/x-protobuf or application/json",
            )
                .into_response();
        };
        if self.waiting.load(Ordering::Relaxed) > FULL_BYTES {
            return (
                StatusCode::SERVICE_UNAVAILABLE,
                [(header::RETRY_AFTER, HeaderValue::from_static("10"))],
                "too much telemetry waits to be stored",
            )
                .into_response();
        }
        // It is read here so that a broken export is refused, and kept as protobuf.
        let export = tokio::task::spawn_blocking(move || -> Result<(Vec<u8>, usize), String> {
            let body = codec::decompress(&headers, "content-encoding", body)?;
            let request: Request = format.decode(&body)?;
            let bytes = request.loaded_bytes();
            let body = match format {
                Format::Proto => body.into(),
                Format::Json => request.encode_to_vec(),
            };
            Ok((body, bytes))
        });
        let kept = match export.await {
            Ok(Ok((_, bytes))) if bytes > LARGEST_BYTES => {
                return (
                    StatusCode::PAYLOAD_TOO_LARGE,
                    "too large once every item has the attributes of its resource; send fewer items together",
                )
                    .into_response();
            }
            Ok(Ok((export, bytes))) => self.keep(project, kind, export, bytes).await,
            Ok(Err(refused)) => return (StatusCode::BAD_REQUEST, refused).into_response(),
            Err(panicked) => Err(panicked.into()),
        };
        match kept {
            Ok(receipt) => {
                let content_type = match format {
                    Format::Proto => "application/x-protobuf",
                    Format::Json => "application/json",
                };
                (
                    [
                        (header::CONTENT_TYPE, HeaderValue::from_static(content_type)),
                        (RECEIPT, HeaderValue::from(receipt)),
                    ],
                    format.encode(&Answer::default()),
                )
                    .into_response()
            }
            Err(error) => {
                tracing::warn!(project_id = %project, ?error, "an export was not kept; its sender has to send it again");
                (
                    StatusCode::SERVICE_UNAVAILABLE,
                    [(header::RETRY_AFTER, HeaderValue::from_static("5"))],
                    "storage failed",
                )
                    .into_response()
            }
        }
    }
}

/// A request with telemetry, whose items share the attributes of a resource.
trait Export: prost::Message {
    /// The size of what is loaded: each item is stored with the attributes of its resource.
    fn loaded_bytes(&self) -> usize;
}

fn loaded_bytes(group: &impl Message, resource: &Option<Resource>, items: usize) -> usize {
    group.encoded_len() + items * resource.as_ref().map_or(0, Message::encoded_len)
}

impl Export for ExportTraceServiceRequest {
    fn loaded_bytes(&self) -> usize {
        let of = |group: &ResourceSpans| {
            let spans = group.scope_spans.iter().map(|scope| scope.spans.len()).sum();
            loaded_bytes(group, &group.resource, spans)
        };
        self.resource_spans.iter().map(of).sum()
    }
}

impl Export for ExportLogsServiceRequest {
    fn loaded_bytes(&self) -> usize {
        let of = |group: &ResourceLogs| {
            let logs = group.scope_logs.iter().map(|scope| scope.log_records.len()).sum();
            loaded_bytes(group, &group.resource, logs)
        };
        self.resource_logs.iter().map(of).sum()
    }
}

impl Export for ExportMetricsServiceRequest {
    fn loaded_bytes(&self) -> usize {
        let points = |metric: &Metric| match &metric.data {
            Some(Data::Gauge(gauge)) => gauge.data_points.len(),
            Some(Data::Sum(sum)) => sum.data_points.len(),
            Some(Data::Histogram(histogram)) => histogram.data_points.len(),
            Some(Data::ExponentialHistogram(histogram)) => histogram.data_points.len(),
            Some(Data::Summary(summary)) => summary.data_points.len(),
            None => 0,
        };
        let of = |group: &ResourceMetrics| {
            let metrics = group.scope_metrics.iter().flat_map(|scope| &scope.metrics);
            loaded_bytes(group, &group.resource, metrics.map(points).sum())
        };
        self.resource_metrics.iter().map(of).sum()
    }
}

fn pack(body: &[u8]) -> std::io::Result<Vec<u8>> {
    let mut packed = GzEncoder::new(Vec::with_capacity(body.len() / 4), Compression::fast());
    packed.write_all(body)?;
    packed.finish()
}

/// What [`Intake::put`] kept.
pub fn unpack(packed: &[u8]) -> std::io::Result<Vec<u8>> {
    let mut body = Vec::new();
    std::io::copy(&mut GzDecoder::new(packed), &mut body)?;
    Ok(body)
}

pub fn now_ms() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|since| since.as_millis() as i64)
        .unwrap_or_default()
}
