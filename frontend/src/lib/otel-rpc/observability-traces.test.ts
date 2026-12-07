// covers: console-logic
import { describe, expect, it } from "vitest";

import { OrderField } from "@/lib/otel-rpc/gen/v1/trace_pb";
import { collectorListRequest, traceRowFromCollector } from "@/lib/otel-rpc/observability-traces";

describe("collectorListRequest", () => {
  it("turns the observability page into a collector page token and order", () => {
    const request = collectorListRequest({
      capability: "answer",
      hasError: true,
      maxDurationMs: 9000,
      minDurationMs: 5000,
      model: "openai/gpt-5-mini",
      ordering: "-duration_ns",
      page: 3,
      pageSize: 25,
      receivedAtGte: new Date("2026-12-01T00:00:00Z"),
      search: "sample",
      serviceName: "sample-trace",
      statusCode: 0,
    });

    expect(request).toMatchObject({
      ascending: false,
      capabilityId: "answer",
      durationNsGte: 5_000_000_000n,
      durationNsLte: 9_000_000_000n,
      hasError: true,
      model: "openai/gpt-5-mini",
      nameContains: "sample",
      orderBy: OrderField.DURATION,
      pageSize: 25,
      pageToken: "50",
      receivedAtMsGte: BigInt(Date.parse("2026-12-01T00:00:00Z")),
      serviceNames: ["sample-trace"],
      statusCode: 0,
    });
    expect(request.startTimeNsGte).toBeUndefined();
  });
});

describe("traceRowFromCollector", () => {
  it("keeps the list columns the table already reads", () => {
    const row = traceRowFromCollector(
      {
        $typeName: "api.v1.SpanRow",
        span: {
          $typeName: "api.v1.Span",
          attributes: { "genai.model": "openai/gpt-5-mini" },
          durationNs: 8_000_000n,
          endTimeNs: 1_700_000_000_008_000_000n,
          events: undefined,
          kind: 1,
          links: undefined,
          name: "sample.trace",
          resourceAttributes: undefined,
          scopeName: "overmind",
          scopeVersion: "",
          serviceName: "sample-trace",
          spanId: "44220486b22a87ba",
          startTimeNs: 1_700_000_000_000_000_000n,
          statusCode: 2,
          statusMessage: "boom",
          traceId: "ab".repeat(16),
        },
        usage: {
          $typeName: "api.v1.Usage",
          model: "openai/gpt-5-mini",
          totalCost: 0.02,
          totalTokens: 40n,
        },
      },
      "project-1"
    );

    expect(row).toMatchObject({
      applicationName: "sample.trace",
      durationNs: 8_000_000,
      error: "boom",
      model: "openai/gpt-5-mini",
      project: "project-1",
      serviceName: "sample-trace",
      spanId: "44220486b22a87ba",
      totalCost: 0.02,
      totalTokens: 40,
      traceId: "ab".repeat(16),
    });
  });
});
