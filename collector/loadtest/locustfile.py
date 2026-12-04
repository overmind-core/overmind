"""Load test for the Rust OTel collector: OTLP protobuf ingest plus Connect reads.

    uvx --with opentelemetry-proto locust -f packages/otel/loadtest/locustfile.py \
        --host http://localhost:4318 --headless -u 50 -r 10 -t 60s

A customer is one service.name (customer-000, ...). Point it at a database from
`cargo run --release -p otel --example seed -- <db> <CUSTOMERS> <SEEDED_TRACES_PER_CUSTOMER>`
so GetTrace hits seeded traces; set SEEDED_TRACES_PER_CUSTOMER=0 for an empty database.
SPANS_PER_TRACE and TRACES_PER_EXPORT set the export batch size.
"""

import os
import random
import time

from locust import FastHttpUser, between, events, task
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
from opentelemetry.proto.common.v1.common_pb2 import AnyValue, InstrumentationScope, KeyValue
from opentelemetry.proto.resource.v1.resource_pb2 import Resource
from opentelemetry.proto.trace.v1.trace_pb2 import ResourceSpans, ScopeSpans, Span

CUSTOMERS = int(os.environ.get("CUSTOMERS", "500"))
SEEDED_TRACES_PER_CUSTOMER = int(os.environ.get("SEEDED_TRACES_PER_CUSTOMER", "10000"))
SPANS_PER_TRACE = int(os.environ.get("SPANS_PER_TRACE", "3"))
TRACES_PER_EXPORT = int(os.environ.get("TRACES_PER_EXPORT", "10"))
SPANS_PER_EXPORT = SPANS_PER_TRACE * TRACES_PER_EXPORT
MODELS = ["openai/gpt-5-mini", "anthropic/claude-sonnet-4.5"]
PROTO = {"content-type": "application/x-protobuf"}
CONNECT = {"content-type": "application/json"}

# Trace ids ingested during the run, read back by GetTrace on an unseeded database.
ingested_trace_ids: list[str] = []


def customer_name(index: int) -> str:
    return f"customer-{index:03d}"


def attr(key: str, value) -> KeyValue:
    if isinstance(value, str):
        return KeyValue(key=key, value=AnyValue(string_value=value))
    if isinstance(value, float):
        return KeyValue(key=key, value=AnyValue(double_value=value))
    return KeyValue(key=key, value=AnyValue(int_value=value))


def export_request(service: str) -> tuple[bytes, list[str]]:
    now = time.time_ns()
    spans, trace_ids = [], []
    for _ in range(TRACES_PER_EXPORT):
        trace_id = os.urandom(16)
        root_id = os.urandom(8)
        trace_ids.append(trace_id.hex())
        spans.append(
            Span(
                trace_id=trace_id,
                span_id=root_id,
                name="agent.run",
                kind=Span.SPAN_KIND_SERVER,
                start_time_unix_nano=now,
                end_time_unix_nano=now + 50_000_000,
                attributes=[attr("user.question", "where is my order?")],
            )
        )
        for i in range(SPANS_PER_TRACE - 1):
            start = now + (i + 1) * 1_000_000
            spans.append(
                Span(
                    trace_id=trace_id,
                    span_id=os.urandom(8),
                    parent_span_id=root_id,
                    name="llm.chat",
                    kind=Span.SPAN_KIND_CLIENT,
                    start_time_unix_nano=start,
                    end_time_unix_nano=start + 20_000_000,
                    attributes=[
                        attr("gen_ai.request.model", random.choice(MODELS)),
                        attr("gen_ai.usage.input_tokens", random.randint(50, 500)),
                        attr("gen_ai.usage.output_tokens", random.randint(10, 200)),
                        attr("cost", round(random.uniform(0.0001, 0.01), 6)),
                    ],
                )
            )
    request = ExportTraceServiceRequest(
        resource_spans=[
            ResourceSpans(
                resource=Resource(attributes=[attr("service.name", service)]),
                scope_spans=[ScopeSpans(scope=InstrumentationScope(name="locust"), spans=spans)],
            )
        ]
    )
    return request.SerializeToString(), trace_ids


class IngestUser(FastHttpUser):
    weight = 3
    wait_time = between(0, 0.05)

    @task
    def export_traces(self):
        body, trace_ids = export_request(customer_name(random.randrange(CUSTOMERS)))
        with self.client.post(
            "/api/v1/traces",
            data=body,
            headers=PROTO,
            name="POST /api/v1/traces",
            catch_response=True,
        ) as response:
            if response.status_code == 200:
                ingested_trace_ids.extend(trace_ids)
                del ingested_trace_ids[:-10_000]
                response.success()
            else:
                response.failure(f"{response.status_code}: {response.text[:200]}")


class ReadUser(FastHttpUser):
    """One customer's dashboard: every list is scoped to its service.name."""

    weight = 1
    wait_time = between(0, 0.1)

    def on_start(self):
        self.customer = random.randrange(CUSTOMERS)
        self.scope = {"serviceNames": [customer_name(self.customer)]}

    def rpc(self, method: str, body: dict, name: str):
        with self.client.post(
            f"/otel.trace.v1.TraceService/{method}",
            json=body,
            headers=CONNECT,
            name=name,
            catch_response=True,
        ) as response:
            if response.status_code == 200:
                response.success()
            else:
                response.failure(f"{response.status_code}: {response.text[:200]}")

    def trace_id(self) -> str | None:
        if SEEDED_TRACES_PER_CUSTOMER:
            n = self.customer + CUSTOMERS * random.randrange(SEEDED_TRACES_PER_CUSTOMER)
            return format(n, "032x")
        return random.choice(ingested_trace_ids) if ingested_trace_ids else None

    @task(4)
    def list_traces(self):
        self.rpc("ListTraces", {"pageSize": 50, **self.scope}, "ListTraces")

    @task(2)
    def list_traces_by_model(self):
        self.rpc(
            "ListTraces",
            {"pageSize": 50, "model": random.choice(MODELS), **self.scope},
            "ListTraces ?model",
        )

    @task(1)
    def list_errors(self):
        self.rpc(
            "ListTraces",
            {"pageSize": 50, "allSpans": True, "hasError": True, **self.scope},
            "ListTraces ?allSpans&hasError",
        )

    @task(4)
    def get_trace(self):
        if trace_id := self.trace_id():
            self.rpc("GetTrace", {"traceId": trace_id}, "GetTrace")

    @task(1)
    def list_models(self):
        self.rpc("ListModels", {}, "ListModels")


@events.quitting.add_listener
def report_span_throughput(environment, **_):
    stats = environment.stats.get("POST /api/v1/traces", "POST")
    if stats.num_requests:
        print(
            f"\ningest: {stats.total_rps:.1f} exports/s = "
            f"{stats.total_rps * SPANS_PER_EXPORT:.0f} spans/s "
            f"({SPANS_PER_EXPORT} spans per export)"
        )
