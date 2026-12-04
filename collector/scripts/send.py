# /// script
# requires-python = ">=3.10"
# dependencies = [
#     "opentelemetry-sdk",
#     "opentelemetry-exporter-otlp-proto-http",
# ]
# ///
"""Send sample agent traces (with events), metrics, and logs to the Rust collector.

uv run packages/otel/examples/send.py
uv run packages/otel/examples/send.py --traces 5 --url http://localhost:4318
"""

import argparse
import json
import random
import time
import urllib.request

from opentelemetry import metrics, trace
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.trace import Status, StatusCode

MODELS = ["openai/gpt-5-mini", "anthropic/claude-sonnet-4.5"]


def send_logs(url: str, service: str, records: list[dict]) -> None:
    payload = {
        "resourceLogs": [
            {
                "resource": {
                    "attributes": [
                        {"key": "service.name", "value": {"stringValue": service}},
                        {
                            "key": "deployment.environment.name",
                            "value": {"stringValue": "development"},
                        },
                    ]
                },
                "scopeLogs": [
                    {
                        "scope": {"name": "send.py", "version": "1.0"},
                        "logRecords": records,
                    }
                ],
            }
        ]
    }
    req = urllib.request.Request(
        f"{url}/api/v1/logs",
        data=json.dumps(payload).encode(),
        headers={"content-type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req):
        pass


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://localhost:4318")
    parser.add_argument("--service", default="python-agent")
    parser.add_argument("--traces", type=int, default=3)
    args = parser.parse_args()

    resource = Resource.create(
        {
            "service.name": args.service,
            "deployment.environment.name": "development",
        }
    )

    tracer_provider = TracerProvider(resource=resource)
    tracer_provider.add_span_processor(
        BatchSpanProcessor(OTLPSpanExporter(endpoint=f"{args.url}/api/v1/traces"))
    )
    trace.set_tracer_provider(tracer_provider)

    meter_provider = MeterProvider(
        resource=resource,
        metric_readers=[
            PeriodicExportingMetricReader(OTLPMetricExporter(endpoint=f"{args.url}/api/v1/metrics"))
        ],
    )
    metrics.set_meter_provider(meter_provider)

    tracer = trace.get_tracer("send.py")
    meter = metrics.get_meter("send.py")
    runs = meter.create_counter("agent.runs", unit="1")
    latency = meter.create_histogram("agent.llm.latency", unit="ms")
    log_records: list[dict] = []

    for i in range(args.traces):
        question = f"Where is order #{1000 + i}?"
        answer = f"Order #{1000 + i} is out for delivery and arrives tomorrow."
        with tracer.start_as_current_span("agent.run") as root:
            ctx = root.get_span_context()
            trace_id = format(ctx.trace_id, "032x")
            root_span_id = format(ctx.span_id, "016x")
            root.set_attribute("overmind.span.type", "agent")
            root.set_attribute("gen_ai.conversation.id", f"conv-{i}")
            root.set_attribute("overmind.input", question)
            root.set_attribute("overmind.output", answer)
            root.set_attribute(
                "overmind.expectations",
                json.dumps(
                    [
                        {"type": "contains", "value": f"#{1000 + i}", "scope": "span"},
                        {"type": "llm", "value": "Answers concisely and politely", "gate": True},
                    ]
                ),
            )
            root.set_attribute("overmind.feedback.thumbs", "up")
            root.add_event("overmind.score", {"score": 0.94, "reason": "grounded answer"})

            model = random.choice(MODELS)

            with tracer.start_as_current_span("llm.chat") as llm:
                llm_span_id = format(llm.get_span_context().span_id, "016x")
                started = time.perf_counter()
                time.sleep(random.uniform(0.01, 0.05))
                llm.set_attribute("gen_ai.operation.name", "chat")
                llm.set_attribute("gen_ai.provider.name", "openrouter")
                llm.set_attribute("gen_ai.request.model", model)
                llm.set_attribute("gen_ai.usage.input_tokens", random.randint(50, 500))
                llm.set_attribute("gen_ai.usage.output_tokens", random.randint(10, 200))
                llm.set_attribute("gen_ai.usage.cache_read.input_tokens", random.randint(0, 40))
                llm.set_attribute("overmind.cost", round(random.uniform(0.0001, 0.01), 6))
                llm.set_attribute(
                    "gen_ai.input.messages",
                    json.dumps(
                        [
                            {"role": "system", "content": "You are a helpful support assistant."},
                            {"role": "user", "content": question},
                        ]
                    ),
                )
                llm.set_attribute(
                    "gen_ai.output.messages",
                    json.dumps([{"role": "assistant", "content": answer}]),
                )
                latency.record(
                    (time.perf_counter() - started) * 1000,
                    {
                        "gen_ai.request.model": model,
                        "trace_id": trace_id,
                        "span_id": llm_span_id,
                    },
                )

            with tracer.start_as_current_span("tool.search") as tool:
                tool_span_id = format(tool.get_span_context().span_id, "016x")
                tool.set_attribute("gen_ai.operation.name", "execute_tool")
                tool.set_attribute("gen_ai.tool.name", "order_lookup")
                tool.set_attribute("gen_ai.tool.call.arguments", json.dumps({"order_id": 1000 + i}))
                failed = random.random() < 0.3
                now_ns = str(time.time_ns())
                if failed:
                    tool.set_status(Status(StatusCode.ERROR, "search backend timeout"))
                    tool.set_attribute("error.type", "TimeoutError")
                    tool.add_event(
                        "exception",
                        {
                            "exception.type": "TimeoutError",
                            "exception.message": "search backend timeout",
                        },
                    )
                    log_records.append(
                        {
                            "timeUnixNano": now_ns,
                            "observedTimeUnixNano": now_ns,
                            "severityNumber": 17,
                            "severityText": "ERROR",
                            "body": {
                                "stringValue": f"order_lookup failed for order #{1000 + i}: timeout"
                            },
                            "traceId": trace_id,
                            "spanId": tool_span_id,
                            "attributes": [
                                {"key": "error.type", "value": {"stringValue": "TimeoutError"}}
                            ],
                        }
                    )
                else:
                    tool.set_attribute(
                        "gen_ai.tool.call.result", json.dumps({"status": "out_for_delivery"})
                    )
                    log_records.append(
                        {
                            "timeUnixNano": now_ns,
                            "observedTimeUnixNano": now_ns,
                            "severityNumber": 9,
                            "severityText": "INFO",
                            "body": {"stringValue": f"completed agent run for order #{1000 + i}"},
                            "traceId": trace_id,
                            "spanId": root_span_id,
                            "attributes": [
                                {
                                    "key": "gen_ai.conversation.id",
                                    "value": {"stringValue": f"conv-{i}"},
                                }
                            ],
                        }
                    )

            runs.add(
                1,
                {
                    "outcome": "error" if failed else "ok",
                    "trace_id": trace_id,
                    "span_id": root_span_id,
                },
            )
            print(f"trace {trace_id} model={model} error={failed}")

    tracer_provider.shutdown()
    meter_provider.shutdown()
    if log_records:
        send_logs(args.url, args.service, log_records)


if __name__ == "__main__":
    main()
