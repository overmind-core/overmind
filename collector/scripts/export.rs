//! Sends one trace and one metric to a running collector:
//! `cargo run -p otel` in one shell, `cargo run -p otel --example export` in another.

use opentelemetry::{
    KeyValue,
    metrics::MeterProvider,
    trace::{Span, TraceContextExt, Tracer, TracerProvider},
};
use opentelemetry_otlp::{MetricExporter, SpanExporter, WithExportConfig};
use opentelemetry_sdk::{Resource, metrics::SdkMeterProvider, trace::SdkTracerProvider};

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let base =
        std::env::var("OTEL_COLLECTOR_URL").unwrap_or_else(|_| "http://localhost:4318".into());
    let resource = Resource::builder()
        .with_service_name("otel-example")
        .build();

    let tracer_provider = SdkTracerProvider::builder()
        .with_resource(resource.clone())
        .with_batch_exporter(
            SpanExporter::builder()
                .with_http()
                .with_endpoint(format!("{base}/api/v1/traces"))
                .build()?,
        )
        .build();
    let meter_provider = SdkMeterProvider::builder()
        .with_resource(resource)
        .with_periodic_exporter(
            MetricExporter::builder()
                .with_http()
                .with_endpoint(format!("{base}/api/v1/metrics"))
                .build()?,
        )
        .build();

    let tracer = tracer_provider.tracer("example");
    let trace_id = tracer.in_span("agent.run", |cx| {
        let mut llm = tracer.start("llm.chat");
        llm.set_attribute(KeyValue::new("gen_ai.request.model", "openai/gpt-5-mini"));
        llm.set_attribute(KeyValue::new("gen_ai.usage.input_tokens", 120));
        llm.set_attribute(KeyValue::new("gen_ai.usage.output_tokens", 30));
        llm.end();
        cx.span().span_context().trace_id()
    });

    meter_provider
        .meter("example")
        .u64_counter("agent.runs")
        .build()
        .add(1, &[KeyValue::new("outcome", "ok")]);

    tracer_provider.shutdown()?;
    meter_provider.shutdown()?;
    println!("exported trace {trace_id}");
    Ok(())
}
