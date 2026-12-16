pub mod builder;
pub mod extract;
pub mod model;
pub mod store;

pub use builder::{DEFAULT_SPAN_LIMIT, GraphBuilder, spawn_worker, spawn_worker_with_delay};
pub use extract::{
    ExtractedEdgeObs, ExtractedEval, ExtractedLlmCall, ExtractedNodeObs, ExtractedToolCall,
    ExtractedTrace, build_collapsed_signature, build_signature, canonicalize_span, compute_path_id,
    extract_trace,
};
pub use model::{
    AmendReport, AmendStatus, CodebaseContext, EdgeKind, EvalKind, ExecutionGraph, GraphEdge,
    GraphNode, GraphPath, NodeCodeContext, NodeKind, PathCodeContext, PathDetail, PathEvalSummary,
    PathLlmCallSummary, PathStep, PathToolCallSummary, PathTraceEvalSummary, PathTraceRef,
    TraceAmendOutcome, make_edge_id,
};
pub use store::GraphStore;

#[cfg(test)]
mod tests {
    use std::{
        sync::{Arc, Mutex},
        time::{Duration, SystemTime, UNIX_EPOCH},
    };

    use anyhow::Result;
    use serde_json::{Value, json};
    use trace_types::{SpanRecord, SpanSource, SpanUsage};

    use super::*;

    fn now_ms() -> i64 {
        SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_millis() as i64)
            .unwrap_or_default()
    }

    struct SpanSpec<'a> {
        trace_id: &'a str,
        span_id: &'a str,
        parent_span_id: Option<&'a str>,
        name: &'a str,
        service: &'a str,
        start_ms: i64,
        dur_ms: i64,
        status_code: i32,
        attrs: Value,
        events: Value,
    }

    fn mk_span(spec: SpanSpec<'_>) -> SpanRecord {
        let attrs_map = spec.attrs.as_object().cloned().unwrap_or_default();
        let usage = SpanUsage::from_attributes(&attrs_map);
        let normalized = trace_types::semconv::normalize_attributes(&attrs_map);
        SpanRecord {
            span_id: spec.span_id.into(),
            trace_id: spec.trace_id.into(),
            parent_span_id: spec.parent_span_id.map(ToString::to_string),
            name: spec.name.into(),
            kind: 1,
            start_time_ns: spec.start_ms * 1_000_000,
            end_time_ns: (spec.start_ms + spec.dur_ms) * 1_000_000,
            duration_ns: spec.dur_ms * 1_000_000,
            status_code: spec.status_code,
            status_message: String::new(),
            service_name: spec.service.into(),
            resource_attrs: json!({ "service.name": spec.service }),
            scope_name: "agent".into(),
            scope_version: "1.0".into(),
            attributes: Value::Object(normalized),
            events: spec.events,
            links: json!([]),
            usage,
            received_at_ms: now_ms(),
        }
    }

    fn flat_span(
        trace_id: &str,
        idx: usize,
        name: &str,
        base_ms: i64,
        output_label: Option<&str>,
    ) -> SpanRecord {
        let attrs = match output_label {
            Some(label) => json!({ "overmind.output.label": label }),
            None => json!({}),
        };
        mk_span(SpanSpec {
            trace_id,
            span_id: &format!("{trace_id}-s{idx}"),
            parent_span_id: None,
            name,
            service: "agent-svc",
            start_ms: base_ms + (idx as i64) * 100,
            dur_ms: 50,
            status_code: 1,
            attrs,
            events: json!([]),
        })
    }

    fn build_t1(base_ms: i64) -> Vec<SpanRecord> {
        // T1: span 1 -> span 2 -> span 4 -> span 8 -> output1
        vec![
            flat_span("T1", 0, "span 1", base_ms, None),
            flat_span("T1", 1, "span 2", base_ms, None),
            flat_span("T1", 2, "span 4", base_ms, None),
            flat_span("T1", 3, "span 8", base_ms, Some("output1")),
        ]
    }

    fn build_t2(base_ms: i64) -> Vec<SpanRecord> {
        // T2: span 2 -> span 1 -> span 1 -> span 2 -> span 4 -> span 8 -> output2 -> span 12 -> output1
        vec![
            flat_span("T2", 0, "span 2", base_ms, None),
            flat_span("T2", 1, "span 1", base_ms, None),
            flat_span("T2", 2, "span 1", base_ms, None),
            flat_span("T2", 3, "span 2", base_ms, None),
            flat_span("T2", 4, "span 4", base_ms, None),
            flat_span("T2", 5, "span 8", base_ms, Some("output2")),
            flat_span("T2", 6, "span 12", base_ms, Some("output1")),
        ]
    }

    fn build_t3(base_ms: i64) -> Vec<SpanRecord> {
        // T3: span 2 -> span 1 -> span 2 -> span 2 -> span 8 -> output2 -> span 14 -> output1 -> span 18 -> output3 -> span 2 -> output2
        vec![
            flat_span("T3", 0, "span 2", base_ms, None),
            flat_span("T3", 1, "span 1", base_ms, None),
            flat_span("T3", 2, "span 2", base_ms, None),
            flat_span("T3", 3, "span 2", base_ms, None),
            flat_span("T3", 4, "span 8", base_ms, Some("output2")),
            flat_span("T3", 5, "span 14", base_ms, Some("output1")),
            flat_span("T3", 6, "span 18", base_ms, Some("output3")),
            flat_span("T3", 7, "span 2", base_ms, Some("output2")),
        ]
    }

    #[test]
    fn merges_three_motivating_traces_with_loops_and_multiple_outputs() {
        let base = now_ms() - 60_000;
        let store = GraphStore::open_in_memory().unwrap();

        let r1 = store.amend_trace(&build_t1(base)).unwrap();
        let r2 = store.amend_trace(&build_t2(base + 1_000)).unwrap();
        let r3 = store.amend_trace(&build_t3(base + 2_000)).unwrap();

        assert_eq!(r1.status, AmendStatus::Inserted);
        assert_eq!(r2.status, AmendStatus::Inserted);
        assert_eq!(r3.status, AmendStatus::Inserted);
        assert_eq!(r3.revision, 3);

        let graph = store.get_graph(None, 50).unwrap();

        // Unique nodes: span 1, 2, 4, 8, 12, 14, 18 + output1, output2, output3 = 10 nodes.
        assert_eq!(graph.nodes.len(), 10);
        assert_eq!(graph.paths.len(), 3);
        assert_eq!(graph.context.total_traces, 3);
        assert_eq!(graph.context.total_spans, 4 + 7 + 8);
        assert_eq!(graph.context.total_paths, 3);
        assert_eq!(graph.context.revision, 3);

        // Entrypoints and exits
        assert_eq!(
            graph.context.entrypoints,
            vec!["span:span 1".to_string(), "span:span 2".to_string()]
        );
        assert_eq!(
            graph.context.exits,
            vec![
                "output:output1".to_string(),
                "output:output2".to_string(),
                "output:output3".to_string(),
            ]
        );

        // Self-loops on span 1 (T2) and span 2 (T3)
        let node_s1 = graph
            .nodes
            .iter()
            .find(|n| n.node_id == "span:span 1")
            .unwrap();
        assert!(node_s1.has_self_loop);
        assert_eq!(node_s1.trace_count, 3);
        assert_eq!(node_s1.span_count, 1 + 2 + 1);

        let node_s2 = graph
            .nodes
            .iter()
            .find(|n| n.node_id == "span:span 2")
            .unwrap();
        assert!(node_s2.has_self_loop);
        assert_eq!(node_s2.trace_count, 3);
        assert_eq!(node_s2.span_count, 1 + 2 + 4);

        assert!(graph.context.loop_nodes.contains(&"span:span 1".to_string()));
        assert!(graph.context.loop_nodes.contains(&"span:span 2".to_string()));

        // Verify key edges exist: forward next, self-loops, multi-hop loop, loop after output3
        let has_edge = |from: &str, to: &str, kind: EdgeKind, is_loop: bool| {
            let eid = make_edge_id(from, to, kind);
            graph
                .edges
                .iter()
                .any(|e| e.edge_id == eid && e.is_loop == is_loop)
        };
        assert!(has_edge("span:span 1", "span:span 2", EdgeKind::Next, false));
        assert!(has_edge("span:span 1", "span:span 2", EdgeKind::Loop, true));
        assert!(has_edge("span:span 1", "span:span 1", EdgeKind::Loop, true));
        assert!(has_edge("span:span 2", "span:span 2", EdgeKind::Loop, true));
        assert!(has_edge(
            "output:output3",
            "span:span 2",
            EdgeKind::Loop,
            true
        ));
        assert!(has_edge(
            "span:span 2",
            "output:output2",
            EdgeKind::Output,
            true
        ));

        // Verify path details for each of the 3 paths
        let d1 = store.get_path_detail(&r1.path_id, 10).unwrap().unwrap();
        assert!(!d1.path.has_loops);
        assert_eq!(d1.path.loop_count, 0);
        assert_eq!(
            d1.path.signature,
            "span 1 -> span 2 -> span 4 -> span 8 -> output:output1"
        );
        assert_eq!(d1.path.trace_count, 1);
        assert_eq!(d1.traces.len(), 1);
        assert_eq!(d1.traces[0].trace_id, "T1");
        assert_eq!(d1.traces[0].output_label.as_deref(), Some("output1"));
        assert!((d1.share_of_traces - (1.0 / 3.0)).abs() < 1e-9);

        let d2 = store.get_path_detail(&r2.path_id, 10).unwrap().unwrap();
        assert!(d2.path.has_loops);
        assert_eq!(d2.path.loop_count, 2); // span 1 self-loop + span 2 loop-back
        assert_eq!(
            d2.path.collapsed_signature,
            "span 2 -> span 1+ -> span 2 -> span 4 -> span 8 -> output:output2 -> span 12 -> output:output1"
        );
        assert_eq!(d2.traces[0].trace_id, "T2");
        assert!(
            d2.path
                .edge_ids
                .contains(&make_edge_id("span:span 1", "span:span 1", EdgeKind::Loop))
        );

        let d3 = store.get_path_detail(&r3.path_id, 10).unwrap().unwrap();
        assert!(d3.path.has_loops);
        assert_eq!(d3.path.loop_count, 4); // span 2 (step 2), span 2 (step 3), span 2 (step 10), output2 (step 11)
        assert_eq!(
            d3.path.collapsed_signature,
            "span 2 -> span 1 -> span 2+ -> span 8 -> output:output2 -> span 14 -> output:output1 -> span 18 -> output:output3 -> span 2 -> output:output2"
        );
        assert_eq!(d3.traces[0].trace_id, "T3");
        assert_eq!(d3.traces[0].output_label.as_deref(), Some("output2"));

        // Node filter in list_paths returns only matching paths
        let paths_with_s12 = store.list_paths(None, Some("span:span 12"), 10).unwrap();
        assert_eq!(paths_with_s12.len(), 1);
        assert_eq!(paths_with_s12[0].path_id, r2.path_id);
    }

    #[test]
    fn tracks_nested_parent_child_spans_depths_and_handles_malformed_parent_cycles() {
        let base = now_ms() - 10_000;
        let spans = vec![
            mk_span(SpanSpec {
                trace_id: "nested-1",
                span_id: "root",
                parent_span_id: None,
                name: "agent.run",
                service: "copilot",
                start_ms: base,
                dur_ms: 500,
                status_code: 1,
                attrs: json!({ "overmind.span.type": "agent" }),
                events: json!([]),
            }),
            mk_span(SpanSpec {
                trace_id: "nested-1",
                span_id: "llm-1",
                parent_span_id: Some("root"),
                name: "llm.plan",
                service: "copilot",
                start_ms: base + 10,
                dur_ms: 100,
                status_code: 1,
                attrs: json!({
                    "gen_ai.operation.name": "chat",
                    "gen_ai.request.model": "openai/gpt-5-mini",
                    "gen_ai.response.finish_reasons": ["tool_calls"]
                }),
                events: json!([]),
            }),
            mk_span(SpanSpec {
                trace_id: "nested-1",
                span_id: "tool-1",
                parent_span_id: Some("root"),
                name: "execute_tool",
                service: "copilot",
                start_ms: base + 120,
                dur_ms: 150,
                status_code: 1,
                attrs: json!({ "gen_ai.tool.name": "search_docs" }),
                events: json!([]),
            }),
            mk_span(SpanSpec {
                trace_id: "nested-1",
                span_id: "db-1",
                parent_span_id: Some("tool-1"),
                name: "pg.query",
                service: "copilot",
                start_ms: base + 140,
                dur_ms: 80,
                status_code: 1,
                attrs: json!({}),
                events: json!([]),
            }),
            mk_span(SpanSpec {
                trace_id: "nested-1",
                span_id: "llm-2",
                parent_span_id: Some("root"),
                name: "llm.answer",
                service: "copilot",
                start_ms: base + 300,
                dur_ms: 150,
                status_code: 1,
                attrs: json!({
                    "gen_ai.operation.name": "chat",
                    "gen_ai.request.model": "openai/gpt-5-mini",
                    "gen_ai.response.finish_reasons": ["stop"]
                }),
                events: json!([]),
            }),
        ];

        let extracted = extract_trace(&spans).unwrap();
        assert_eq!(extracted.max_depth, 2);
        let step_summary: Vec<(&str, u32)> = extracted
            .steps
            .iter()
            .map(|s| (s.node_id.as_str(), s.depth))
            .collect();
        assert_eq!(
            step_summary,
            vec![
                ("agent:agent.run", 0),
                ("llm:llm.plan", 1),
                ("tool:search_docs", 1),
                ("span:pg.query", 2),
                ("llm:llm.answer", 1),
                ("output:stop", 1),
            ]
        );
        assert_eq!(
            extracted.signature,
            "agent.run -> llm.plan -> tool:search_docs -> pg.query -> llm.answer -> output:stop"
        );

        // Direct and structural Child edges + sequential Next edges + Output edge
        let edge_ids: Vec<&str> = extracted.edges.iter().map(|e| e.edge_id.as_str()).collect();
        assert!(edge_ids.contains(&"agent:agent.run->llm:llm.plan:child"));
        assert!(edge_ids.contains(&"agent:agent.run->tool:search_docs:child"));
        assert!(edge_ids.contains(&"agent:agent.run->llm:llm.answer:child"));
        assert!(edge_ids.contains(&"tool:search_docs->span:pg.query:child"));
        assert!(edge_ids.contains(&"llm:llm.plan->tool:search_docs:next"));
        assert!(edge_ids.contains(&"span:pg.query->llm:llm.answer:next"));
        assert!(edge_ids.contains(&"llm:llm.answer->output:stop:output"));

        // Malformed parent cycle (a -> b -> a) + missing orphan parent must terminate and include all spans
        let cyclic_spans = vec![
            mk_span(SpanSpec {
                trace_id: "bad-parents",
                span_id: "a",
                parent_span_id: Some("b"),
                name: "step_a",
                service: "svc",
                start_ms: base,
                dur_ms: 10,
                status_code: 1,
                attrs: json!({}),
                events: json!([]),
            }),
            mk_span(SpanSpec {
                trace_id: "bad-parents",
                span_id: "b",
                parent_span_id: Some("a"),
                name: "step_b",
                service: "svc",
                start_ms: base + 10,
                dur_ms: 10,
                status_code: 1,
                attrs: json!({}),
                events: json!([]),
            }),
            mk_span(SpanSpec {
                trace_id: "bad-parents",
                span_id: "c",
                parent_span_id: Some("missing-parent"),
                name: "step_c",
                service: "svc",
                start_ms: base + 20,
                dur_ms: 10,
                status_code: 1,
                attrs: json!({}),
                events: json!([]),
            }),
        ];
        let cyclic_extracted = extract_trace(&cyclic_spans).unwrap();
        assert_eq!(cyclic_extracted.steps.len(), 3);
    }

    #[test]
    fn incremental_amendment_is_idempotent_and_replaces_late_arriving_spans_cleanly() {
        let base = now_ms() - 30_000;
        let store = GraphStore::open_in_memory().unwrap();

        let t1 = build_t1(base);
        let o1 = store.amend_trace(&t1).unwrap();
        assert_eq!(o1.status, AmendStatus::Inserted);
        assert_eq!(o1.revision, 1);

        // Re-amending identical trace is a strict no-op (no revision bump, no double counting)
        let o1_dup = store.amend_trace(&t1).unwrap();
        assert_eq!(o1_dup.status, AmendStatus::Unchanged);
        assert_eq!(o1_dup.revision, 1);
        let g1 = store.get_graph(None, 50).unwrap();
        assert_eq!(g1.context.total_traces, 1);
        assert_eq!(g1.paths[0].trace_count, 1);

        // Amend T2 -> revision 2
        let t2 = build_t2(base + 1_000);
        let o2 = store.amend_trace(&t2).unwrap();
        assert_eq!(o2.status, AmendStatus::Inserted);
        assert_eq!(o2.revision, 2);

        // Add a late-arriving span to T1 -> cleanly replaces old T1 path and bumps revision to 3
        let mut t1_extended = t1;
        t1_extended.push(flat_span("T1", 4, "span 99", base, Some("output_late")));
        let o1_updated = store.amend_trace(&t1_extended).unwrap();
        assert_eq!(o1_updated.status, AmendStatus::Updated);
        assert_eq!(o1_updated.revision, 3);
        assert_ne!(o1_updated.path_id, o1.path_id);

        let g3 = store.get_graph(None, 50).unwrap();
        assert_eq!(g3.context.total_traces, 2);
        assert_eq!(g3.paths.len(), 2);
        // Old T1 path must be gone (zero stale drift)
        assert!(store.get_path_detail(&o1.path_id, 10).unwrap().is_none());
        let new_detail = store
            .get_path_detail(&o1_updated.path_id, 10)
            .unwrap()
            .unwrap();
        assert_eq!(new_detail.path.trace_count, 1);
        assert!(
            new_detail
                .path
                .node_ids
                .contains(&"span:span 99".to_string())
        );
    }

    #[test]
    fn extracts_codebase_context_evals_llm_tool_summaries_and_never_zero_fills_missing_scores() {
        let base = now_ms() - 20_000;
        let store = GraphStore::open_in_memory().unwrap();

        // Trace A (service: support-agent): full code context + LLM + tool + scores + expectations + feedback
        let trace_a = vec![
            mk_span(SpanSpec {
                trace_id: "trace-a",
                span_id: "a-root",
                parent_span_id: None,
                name: "support.handle",
                service: "support-agent",
                start_ms: base,
                dur_ms: 800,
                status_code: 1,
                attrs: json!({
                    "overmind.span.type": "agent",
                    "code.filepath": "src/agents/support.py",
                    "code.function": "handle_ticket",
                    "code.namespace": "support.agent",
                    "code.lineno": 42,
                    "overmind.capability.id": "cap.support.triage",
                    "overmind.agent.name": "support_copilot",
                    "overmind.score.helpfulness": 0.9,
                    "exgentic.reward": 0.7,
                    "overmind.expectations": [
                        { "name": "mentions_policy", "passed": true },
                        { "name": "valid_json", "status": "failed" }
                    ],
                    "overmind.feedback.rating": "thumbs_up",
                    "overmind.feedback.comment": "great help"
                }),
                events: json!([
                    {
                        "name": "overmind.score",
                        "attributes": { "name": "accuracy", "score": 0.8 }
                    },
                    {
                        "name": "overmind.feedback",
                        "attributes": { "name": "user_review", "rating": "thumbs_down", "score": 0.2 }
                    }
                ]),
            }),
            mk_span(SpanSpec {
                trace_id: "trace-a",
                span_id: "a-llm",
                parent_span_id: Some("a-root"),
                name: "llm.chat",
                service: "support-agent",
                start_ms: base + 50,
                dur_ms: 300,
                status_code: 1,
                attrs: json!({
                    "gen_ai.operation.name": "chat",
                    "gen_ai.request.model": "openai/gpt-5-mini",
                    "gen_ai.response.model": "openai/gpt-5-mini-2026-01",
                    "gen_ai.usage.input_tokens": 400,
                    "gen_ai.usage.output_tokens": 100,
                    "gen_ai.usage.total_tokens": 500,
                    "gen_ai.response.finish_reasons": ["stop"],
                    "overmind.cost": 0.0042,
                    "code.filepath": "src/llm/client.py",
                    "code.function": "complete"
                }),
                events: json!([]),
            }),
            mk_span(SpanSpec {
                trace_id: "trace-a",
                span_id: "a-tool",
                parent_span_id: Some("a-root"),
                name: "execute_tool",
                service: "support-agent",
                start_ms: base + 400,
                dur_ms: 120,
                status_code: 2,
                attrs: json!({
                    "gen_ai.tool.name": "lookup_order",
                    "code.filepath": "src/tools/orders.py",
                    "code.function": "lookup_order"
                }),
                events: json!([]),
            }),
        ];

        // Trace B (service: billing-agent): NO evals at all -> avg_eval_score MUST stay None!
        let trace_b = vec![mk_span(SpanSpec {
            trace_id: "trace-b",
            span_id: "b-root",
            parent_span_id: None,
            name: "billing.invoice",
            service: "billing-agent",
            start_ms: base + 2_000,
            dur_ms: 150,
            status_code: 1,
            attrs: json!({
                "overmind.span.type": "chain",
                "code.filepath": "src/billing.py",
                "code.function": "generate_invoice",
                "overmind.expectations": [
                    { "name": "has_amount", "passed": true }
                ]
            }),
            events: json!([]),
        })];

        let oa = store.amend_trace(&trace_a).unwrap();
        let ob = store.amend_trace(&trace_b).unwrap();

        // Full graph context
        let graph = store.get_graph(None, 50).unwrap();
        assert_eq!(
            graph.context.services,
            vec!["billing-agent".to_string(), "support-agent".to_string()]
        );
        assert!(
            graph
                .context
                .code_files
                .contains(&"src/agents/support.py".to_string())
        );
        assert!(
            graph
                .context
                .code_functions
                .contains(&"handle_ticket".to_string())
        );
        assert!(
            graph
                .context
                .capabilities
                .contains(&"cap.support.triage".to_string())
        );
        assert!(
            graph
                .context
                .models
                .contains(&"openai/gpt-5-mini-2026-01".to_string())
        );
        assert!(graph.context.tools.contains(&"lookup_order".to_string()));

        // Service-filtered graph only contains support-agent
        let support_graph = store.get_graph(Some("support-agent"), 50).unwrap();
        assert_eq!(support_graph.context.total_traces, 1);
        assert_eq!(support_graph.context.services, vec!["support-agent"]);
        assert!(
            !support_graph
                .context
                .code_files
                .contains(&"src/billing.py".to_string())
        );

        // PathDetail for trace-a
        let detail_a = store.get_path_detail(&oa.path_id, 10).unwrap().unwrap();
        assert_eq!(detail_a.llm_calls.len(), 1);
        assert_eq!(
            detail_a.llm_calls[0].model.as_deref(),
            Some("openai/gpt-5-mini-2026-01")
        );
        assert_eq!(detail_a.llm_calls[0].avg_input_tokens, Some(400.0));
        assert_eq!(detail_a.llm_calls[0].avg_output_tokens, Some(100.0));
        assert_eq!(detail_a.llm_calls[0].total_cost_usd, 0.0042);
        assert_eq!(detail_a.llm_calls[0].finish_reasons, vec!["stop"]);

        assert_eq!(detail_a.tool_calls.len(), 1);
        assert_eq!(detail_a.tool_calls[0].tool_name, "lookup_order");
        assert_eq!(detail_a.tool_calls[0].error_count, 1);

        // Evals: helpfulness (0.9), exgentic.reward (0.7), accuracy (0.8),
        // mentions_policy (pass), valid_json (fail), rating (thumbs_up), user_review (thumbs_down, 0.2)
        assert_eq!(detail_a.path.eval_count, 7);
        let expected_avg = (0.9 + 0.7 + 0.8 + 0.2) / 4.0;
        assert!((detail_a.path.avg_eval_score.unwrap() - expected_avg).abs() < 1e-9);
        assert!(
            detail_a
                .evals
                .iter()
                .any(|e| e.kind == EvalKind::Score && e.name == "helpfulness")
        );
        assert!(detail_a.evals.iter().any(|e| e.kind == EvalKind::Expectation
            && e.name == "valid_json"
            && e.failed_count == 1));
        assert!(detail_a.evals.iter().any(|e| e.kind == EvalKind::Feedback
            && e.name == "rating"
            && e.passed_count == 1));
        assert!(
            detail_a
                .code_context
                .capabilities
                .contains(&"cap.support.triage".to_string())
        );

        // PathDetail for trace-b: has a boolean expectation only, NO numeric score -> avg_eval_score MUST be None!
        let detail_b = store.get_path_detail(&ob.path_id, 10).unwrap().unwrap();
        assert_eq!(detail_b.path.eval_count, 1);
        assert_eq!(detail_b.path.avg_eval_score, None);
        assert_eq!(
            detail_b.traces[0]
                .eval_summary
                .as_ref()
                .unwrap()
                .avg_score,
            None
        );
    }

    struct DynamicSource(Arc<Mutex<Vec<SpanRecord>>>);

    impl SpanSource for DynamicSource {
        fn recent_spans(&self, since_received_ms: i64, limit: usize) -> Result<Vec<SpanRecord>> {
            let guard = self.0.lock().unwrap();
            Ok(guard
                .iter()
                .filter(|s| s.received_at_ms >= since_received_ms)
                .take(limit)
                .cloned()
                .collect())
        }
    }

    #[tokio::test]
    async fn builder_and_spawn_worker_amend_incrementally() {
        let base = now_ms() - 5_000;
        let backing = Arc::new(Mutex::new(build_t1(base)));
        let source = Arc::new(DynamicSource(Arc::clone(&backing)));
        let store = GraphStore::open_in_memory().unwrap();
        let builder = Arc::new(GraphBuilder::new(source, store.clone(), 7));

        // First pass amends T1
        let rep1 = builder.amend_once().unwrap();
        assert_eq!(rep1.scanned_traces, 1);
        assert_eq!(rep1.amended_traces, 1);
        assert_eq!(rep1.skipped_traces, 0);
        assert_eq!(rep1.revision, 1);

        // Second pass with no new spans is a no-op
        let rep2 = builder.amend_once().unwrap();
        assert_eq!(rep2.scanned_traces, 1);
        assert_eq!(rep2.amended_traces, 0);
        assert_eq!(rep2.skipped_traces, 1);
        assert_eq!(rep2.revision, 1);

        // Add T2 and spawn worker; immediate startup tick should pick up T2
        backing.lock().unwrap().extend(build_t2(base + 1_000));
        let handle = spawn_worker(Arc::clone(&builder), Duration::from_secs(60));

        // Poll briefly for the immediate startup pass to complete
        let mut converged = false;
        for _ in 0..50 {
            if store.revision().unwrap() >= 2 {
                converged = true;
                break;
            }
            tokio::time::sleep(Duration::from_millis(20)).await;
        }
        handle.abort();

        assert!(converged, "spawn_worker did not run immediate startup pass");
        let g = store.get_graph(None, 20).unwrap();
        assert_eq!(g.context.total_traces, 2);
        assert_eq!(g.paths.len(), 2);
    }

    #[test]
    fn persists_graph_across_duckdb_reopen() {
        let base = now_ms() - 5_000;
        let tmp_dir = std::env::temp_dir().join(format!(
            "overmind_graph_test_{}_{}",
            std::process::id(),
            base
        ));
        std::fs::create_dir_all(&tmp_dir).unwrap();
        let db_path = tmp_dir.join("graph.duckdb");

        {
            let store = GraphStore::open(&db_path).unwrap();
            store.amend_trace(&build_t1(base)).unwrap();
            store.amend_trace(&build_t2(base + 1_000)).unwrap();
        }

        {
            let old = duckdb::Connection::open(&db_path).unwrap();
            old.execute_batch(
                "CREATE INDEX IF NOT EXISTS graph_traces_service_idx ON graph_traces (service_name);
                 CREATE INDEX IF NOT EXISTS graph_traces_path_idx ON graph_traces (path_id);
                 CREATE INDEX IF NOT EXISTS graph_traces_start_idx ON graph_traces (start_time_ns);",
            )
            .unwrap();
        }

        {
            let reopened = GraphStore::open(&db_path).unwrap();
            let graph = reopened.get_graph(None, 50).unwrap();
            assert_eq!(graph.context.total_traces, 2);
            assert_eq!(graph.context.revision, 2);
            assert_eq!(graph.paths.len(), 2);
            // Re-amending T1 after reopen is still idempotent
            let outcome = reopened.amend_trace(&build_t1(base)).unwrap();
            assert_eq!(outcome.status, AmendStatus::Unchanged);
            assert_eq!(outcome.revision, 2);
        }

        let migrated = duckdb::Connection::open(&db_path).unwrap();
        let obsolete: i64 = migrated
            .query_row(
                "SELECT count(*) FROM duckdb_indexes() WHERE table_name = 'graph_traces'
                 AND index_name IN ('graph_traces_service_idx', 'graph_traces_path_idx', 'graph_traces_start_idx')",
                [],
                |row| row.get(0),
            )
            .unwrap();
        assert_eq!(obsolete, 0);
        drop(migrated);
        let _ = std::fs::remove_dir_all(&tmp_dir);
    }
}
