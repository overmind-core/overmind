use std::{
    collections::HashMap,
    ops::ControlFlow,
    sync::Arc,
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};

use anyhow::Result;
use serde_json::{Map, Value, json};
use sha2::{Digest, Sha256};
use trace_types::{Change, SpanKey, SpanSource, group_key};

use crate::{
    model::{SignalCatalogItem, SignalEvent, SignalSubscription},
    rules::{Detector, GroupFacts, RuleHit, SignalRule, builtin_rules},
    store::{Progress, SignalStore, utc_date_from_ms},
};

pub const DEFAULT_WINDOW_DAYS: i64 = 30;
const MS_PER_DAY: i64 = 24 * 60 * 60 * 1000;
/// Groups judged together. Each holds a few excerpts for each signal it shows.
const GROUPS_PER_PASS: usize = 128;
/// Finding the groups that changed reads a few columns of every recent span.
const GROUPS_PER_LOOKUP: usize = 4_096;

type Subscriptions = HashMap<(String, String), SignalSubscription>;

pub struct SignalRunner {
    source: Arc<dyn SpanSource>,
    store: SignalStore,
    rules: Vec<SignalRule>,
    window_ms: i64,
}

/// The signals that are on, as one run knows them.
struct Config {
    subscriptions: Subscriptions,
    /// Changes when a signal, a threshold or a switch does.
    digest: String,
}

/// One group of spans with the detectors that watch it.
struct Watched {
    facts: GroupFacts,
    detectors: Vec<(SignalCatalogItem, Box<dyn Detector>)>,
}

impl SignalRunner {
    pub fn new(source: Arc<dyn SpanSource>, store: SignalStore) -> Self {
        Self {
            source,
            store,
            rules: builtin_rules(),
            window_ms: DEFAULT_WINDOW_DAYS * MS_PER_DAY,
        }
    }

    pub fn with_window_days(mut self, days: i64) -> Self {
        self.window_ms = days.max(1) * MS_PER_DAY;
        self
    }

    /// Judges every group that changed since the last run, and returns how many signals it added.
    pub fn run_once(&self) -> Result<usize> {
        self.run_for(Duration::MAX)
    }

    /// As `run_once`, but starts no further groups after `budget`. The next run goes on from there.
    ///
    /// Groups with new spans come first. A new or changed signal also applies to the groups of the
    /// window that did not change, and those follow.
    pub fn run_for(&self, budget: Duration) -> Result<usize> {
        let Some(latest) = self.source.latest_change()? else {
            return Ok(0);
        };
        let newest = Change::end_of(latest);
        let started = Instant::now();
        let config = self.config()?;
        let mut progress = match self.store.progress()? {
            Some(progress) => progress,
            None => Progress {
                live: newest.clone(),
                sweep: Some(Change::default()),
                config: config.digest.clone(),
            },
        };
        if progress.config != config.digest {
            progress.sweep = Some(Change::default());
            progress.config = config.digest.clone();
        }
        self.store.save_progress(&progress)?;

        let mut created = 0;
        loop {
            let live = progress.live.clone();
            let sweeping = progress.live >= newest;
            let (after, until) = match &progress.sweep {
                Some(sweep) if sweeping => (sweep.clone(), live),
                None if sweeping => return Ok(created),
                _ => (live, newest.clone()),
            };
            let changed = self.source.changed(
                SpanKey::Group,
                &after,
                &until,
                self.since_ms(),
                GROUPS_PER_LOOKUP,
            )?;
            for groups in changed.chunks(GROUPS_PER_PASS) {
                let keys: Vec<String> = groups.iter().map(|group| group.key.clone()).collect();
                created += self.judge(&keys, &config)?;
                let reached = groups.last().cloned();
                if sweeping {
                    progress.sweep = reached;
                } else if let Some(reached) = reached {
                    progress.live = reached;
                }
                self.store.save_progress(&progress)?;
                // Not before the first pass: finding the groups can take the whole budget.
                if started.elapsed() >= budget {
                    return Ok(created);
                }
            }
            if changed.len() < GROUPS_PER_LOOKUP {
                if sweeping {
                    progress.sweep = None;
                } else {
                    progress.live = until;
                }
                self.store.save_progress(&progress)?;
            }
        }
    }

    fn since_ms(&self) -> i64 {
        now_ms().saturating_sub(self.window_ms)
    }

    fn config(&self) -> Result<Config> {
        let subscriptions: Subscriptions = self
            .store
            .list_subscriptions(None)?
            .into_iter()
            .map(|s| ((s.service_name.clone(), s.signal_type.clone()), s))
            .collect();
        let mut switches: Vec<_> = subscriptions
            .values()
            .map(|s| (&s.service_name, &s.signal_type, s.enabled, &s.config))
            .collect();
        switches.sort_by_key(|(service, signal, ..)| (*service, *signal));
        let builtin: Vec<_> = self
            .rules
            .iter()
            .map(|rule| (&rule.item.signal_type, &rule.item.default_params))
            .collect();
        let digest = sha256_hex(&json!([switches, builtin]).to_string());
        Ok(Config {
            subscriptions,
            digest,
        })
    }

    /// Reads the spans of `groups` once and stores the signals they show.
    fn judge(&self, groups: &[String], config: &Config) -> Result<usize> {
        let mut watched = self.watch(groups, self.since_ms(), &|service| {
            self.detectors(service, config)
        })?;
        watched.sort_by(|(a, ..), (b, ..)| a.cmp(b));
        let mut created = 0;
        for ((service, _), group) in watched {
            for (item, detector) in group.detectors {
                if let Some(hit) = detector.finish(&group.facts)
                    && self.persist_hit(&item, &service, &group.facts, hit)?
                {
                    created += 1;
                }
            }
        }
        Ok(created)
    }

    fn detectors(
        &self,
        service: &str,
        config: &Config,
    ) -> Vec<(SignalCatalogItem, Box<dyn Detector>)> {
        let mut detectors = Vec::new();
        for rule in &self.rules {
            let (enabled, params) = resolve_config(&rule.item, service, &config.subscriptions);
            if enabled {
                detectors.push((rule.item.clone(), (rule.start)(&params)));
            }
        }
        detectors
    }

    /// Shows each span of `groups` to the detectors of its service and group.
    fn watch(
        &self,
        groups: &[String],
        since_ms: i64,
        detectors: &dyn Fn(&str) -> Vec<(SignalCatalogItem, Box<dyn Detector>)>,
    ) -> Result<Vec<((String, String), Watched)>> {
        let mut watched: HashMap<(String, String), Watched> = HashMap::new();
        self.source
            .for_each_span(SpanKey::Group, groups, since_ms, &mut |span| {
                let key = group_key(&span.attributes, &span.trace_id);
                let group = watched
                    .entry((span.service_name.clone(), key))
                    .or_insert_with_key(|(service, key)| Watched {
                        facts: GroupFacts::new(key.clone()),
                        detectors: detectors(service),
                    });
                group.facts.see(&span);
                for (_, detector) in &mut group.detectors {
                    detector.see(&span);
                }
                ControlFlow::Continue(())
            })?;
        Ok(watched.into_iter().collect())
    }

    fn persist_hit(
        &self,
        item: &SignalCatalogItem,
        service_name: &str,
        group: &GroupFacts,
        hit: RuleHit,
    ) -> Result<bool> {
        let occurred_at_ms = group.occurred_at_ms();
        let dedupe_key = sha256_hex(&format!(
            "{service_name}:{}:{}:{}",
            item.signal_type,
            group.key,
            utc_date_from_ms(occurred_at_ms)
        ));
        self.store.insert_event(&SignalEvent {
            id: format!("sig_{}", &dedupe_key[..24]),
            signal_type: item.signal_type.clone(),
            severity: item.severity,
            service_name: service_name.to_string(),
            trace_id: first_trace(&hit, group),
            message: hit.message,
            details: hit.details,
            conversation_id: group
                .key
                .strip_prefix("conversation:")
                .map(ToString::to_string),
            dedupe_key,
            occurred_at_ms,
            seen_at_ms: None,
        })
    }
}

fn first_trace(hit: &RuleHit, group: &GroupFacts) -> String {
    hit.details
        .trace_ids
        .first()
        .or(group.trace_ids.first())
        .cloned()
        .unwrap_or_default()
}

pub fn resolve_config(
    item: &SignalCatalogItem,
    service_name: &str,
    subs: &HashMap<(String, String), SignalSubscription>,
) -> (bool, Value) {
    let sub = if !service_name.is_empty() {
        subs.get(&(service_name.to_string(), item.signal_type.clone()))
            .or_else(|| subs.get(&(String::new(), item.signal_type.clone())))
    } else {
        subs.get(&(String::new(), item.signal_type.clone()))
    };

    match sub {
        Some(s) => (s.enabled, merge_objects(&item.default_params, &s.config)),
        None => (item.default_enabled, item.default_params.clone()),
    }
}

fn merge_objects(defaults: &Value, overrides: &Value) -> Value {
    let mut merged: Map<String, Value> = defaults.as_object().cloned().unwrap_or_default();
    if let Some(map) = overrides.as_object() {
        for (k, v) in map {
            merged.insert(k.clone(), v.clone());
        }
    }
    Value::Object(merged)
}

fn sha256_hex(input: &str) -> String {
    let digest = Sha256::digest(input.as_bytes());
    let mut out = String::with_capacity(64);
    for b in digest {
        use std::fmt::Write as _;
        let _ = write!(&mut out, "{b:02x}");
    }
    out
}

pub fn now_ms() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis() as i64)
        .unwrap_or_default()
}

#[cfg(test)]
mod tests {
    use serde_json::json;
    use trace_types::{SpanRecord, SpanUsage};

    use super::*;
    use crate::{
        model::SignalSeverity,
        store::ListEventsFilter,
    };

    fn source(spans: Vec<SpanRecord>) -> Arc<otel::Store> {
        let store = otel::Store::in_memory().unwrap();
        store.insert_spans(spans).unwrap();
        Arc::new(store)
    }

    struct SpanSpec<'a> {
        trace_id: &'a str,
        span_id: &'a str,
        name: &'a str,
        service: &'a str,
        start_ms: i64,
        dur_ms: i64,
        status_code: i32,
        status_message: &'a str,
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
            parent_span_id: None,
            name: spec.name.into(),
            kind: 1,
            start_time_ns: spec.start_ms * 1_000_000,
            end_time_ns: (spec.start_ms + spec.dur_ms) * 1_000_000,
            duration_ns: spec.dur_ms * 1_000_000,
            status_code: spec.status_code,
            status_message: spec.status_message.into(),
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

    #[test]
    fn evaluates_all_sixteen_builtin_rules_and_deduplicates_on_rerun() {
        let now = now_ms();
        let mut spans = vec![
            // Trace 1: errors + slow_trace + high_cost + high_tokens + secret_leak + low_score + context_bloat + output_truncation
            mk_span(SpanSpec {
                trace_id: "trace-1",
                span_id: "s1",
                name: "llm.chat",
                service: "support-bot",
                start_ms: now - 10_000,
                dur_ms: 6_500,
                status_code: 2,
                status_message: "upstream 500 internal error",
                attrs: json!({
                    "gen_ai.operation.name": "chat",
                    "gen_ai.request.model": "openai/gpt-5-mini",
                    "gen_ai.usage.input_tokens": 15_000,
                    "gen_ai.usage.output_tokens": 5_000,
                    "gen_ai.usage.total_tokens": 20_000,
                    "gen_ai.response.finish_reasons": ["length"],
                    "overmind.cost": 0.12,
                    "overmind.input": "help me",
                    "overmind.output": "try key sk-live-secret12345678",
                    "overmind.score.helpfulness": 0.4,
                }),
                events: json!([]),
            }),
            // Trace 2: tool_loop (3 calls to search_kb) + tool_errors + rate_limit_or_timeout
            mk_span(SpanSpec {
                trace_id: "trace-2",
                span_id: "t1",
                name: "execute_tool",
                service: "support-bot",
                start_ms: now - 5_000,
                dur_ms: 100,
                status_code: 2,
                status_message: "504 search backend timeout",
                attrs: json!({ "gen_ai.tool.name": "search_kb" }),
                events: json!([]),
            }),
            mk_span(SpanSpec {
                trace_id: "trace-2",
                span_id: "t2",
                name: "execute_tool",
                service: "support-bot",
                start_ms: now - 4_500,
                dur_ms: 100,
                status_code: 1,
                status_message: "",
                attrs: json!({ "gen_ai.tool.name": "search_kb" }),
                events: json!([]),
            }),
            mk_span(SpanSpec {
                trace_id: "trace-2",
                span_id: "t3",
                name: "execute_tool",
                service: "support-bot",
                start_ms: now - 4_000,
                dur_ms: 100,
                status_code: 1,
                status_message: "",
                attrs: json!({ "gen_ai.tool.name": "search_kb" }),
                events: json!([]),
            }),
            // Trace 3: empty_output + low_score (event) + failed_expectations + negative_feedback (event + attr)
            mk_span(SpanSpec {
                trace_id: "trace-3",
                span_id: "e1",
                name: "llm.chat",
                service: "support-bot",
                start_ms: now - 3_000,
                dur_ms: 200,
                status_code: 1,
                status_message: "",
                attrs: json!({
                    "gen_ai.operation.name": "chat",
                    "gen_ai.request.model": "openai/gpt-5-mini",
                    "overmind.input": "summarize ticket",
                    "overmind.expectations": [
                        {"name": "mentions_refund", "passed": true},
                        {"name": "valid_json", "passed": false, "reason": "missing closing brace"}
                    ],
                    "overmind.feedback.rating": "thumbs_down",
                    "overmind.feedback.comment": "unhelpful answer"
                }),
                events: json!([
                    {
                        "name": "overmind.score",
                        "time_unix_nano": (now - 2_900) * 1_000_000,
                        "attributes": { "score": 0.5, "reason": "missing summary" }
                    },
                    {
                        "name": "overmind.feedback",
                        "time_unix_nano": (now - 2_800) * 1_000_000,
                        "attributes": { "score": 0.2, "reason": "wrong tone" }
                    }
                ]),
            }),
            // Trace 4: safety_or_refusal (OpenRouter Gemini SAFETY 403)
            mk_span(SpanSpec {
                trace_id: "trace-4",
                span_id: "sf1",
                name: "llm.chat",
                service: "support-bot",
                start_ms: now - 2_000,
                dur_ms: 150,
                status_code: 2,
                status_message: "403: Gemini blocked the request: SAFETY",
                attrs: json!({
                    "gen_ai.operation.name": "chat",
                    "gen_ai.request.model": "google/gemini-2.5-flash",
                    "gen_ai.response.finish_reasons": ["safety"],
                }),
                events: json!([]),
            }),
        ];

        // Trace 5: excessive_llm_calls (8 LLM spans)
        for i in 0..8 {
            spans.push(mk_span(SpanSpec {
                trace_id: "trace-5",
                span_id: &format!("llm-{i}"),
                name: "llm.chat",
                service: "support-bot",
                start_ms: now - 1_500 + (i as i64) * 50,
                dur_ms: 40,
                status_code: 1,
                status_message: "",
                attrs: json!({
                    "gen_ai.operation.name": "chat",
                    "gen_ai.request.model": "openai/gpt-5-mini",
                    "overmind.input": "step",
                    "overmind.output": "ok",
                }),
                events: json!([]),
            }));
        }

        let store = SignalStore::in_memory().unwrap();
        let runner = SignalRunner::new(source(spans), store.clone());

        let created = runner.run_once().unwrap();
        assert!(created >= 16);

        // Re-running is idempotent via dedupe_key.
        let created_again = runner.run_once().unwrap();
        assert_eq!(created_again, 0);

        let page = store
            .list_events(&ListEventsFilter::default(), 0, 100)
            .unwrap();
        let types: Vec<&str> = page.events.iter().map(|e| e.signal_type.as_str()).collect();
        for expected in [
            "errors",
            "tool_errors",
            "rate_limit_or_timeout",
            "tool_loop",
            "slow_trace",
            "excessive_llm_calls",
            "high_cost",
            "high_tokens",
            "context_bloat",
            "empty_output",
            "output_truncation",
            "low_score",
            "failed_expectations",
            "negative_feedback",
            "secret_leak",
            "safety_or_refusal",
        ] {
            assert!(types.contains(&expected), "missing rule {expected}");
        }

        // Secret leak evidence must redact the raw API key.
        let secret_ev = page
            .events
            .iter()
            .find(|e| e.signal_type == "secret_leak")
            .unwrap();
        let out = secret_ev.details.evidence[0].output.as_deref().unwrap();
        assert!(!out.contains("sk-live-secret12345678"));
        assert!(out.contains("[REDACTED]"));
    }

    #[test]
    fn clean_trace_triggers_zero_false_positives() {
        let now = now_ms();
        let spans = vec![mk_span(SpanSpec {
            trace_id: "trace-clean",
            span_id: "c1",
            name: "llm.chat",
            service: "support-bot",
            start_ms: now - 1_000,
            dur_ms: 400,
            status_code: 1,
            status_message: "",
            attrs: json!({
                "gen_ai.operation.name": "chat",
                "gen_ai.request.model": "openai/gpt-5-mini",
                "gen_ai.usage.input_tokens": 500,
                "gen_ai.usage.output_tokens": 200,
                "gen_ai.usage.total_tokens": 700,
                "gen_ai.response.finish_reasons": ["stop"],
                "overmind.cost": 0.001,
                "overmind.input": "Explain HTTP 504 timeout and safety filters",
                "overmind.output": "A 504 means gateway timeout and safety filters block harmful content.",
                "overmind.score.quality": 0.95,
                "overmind.expectations": [{"name": "helpful", "passed": true, "status": "passed"}],
                "overmind.feedback.rating": "thumbs_up",
                "overmind.feedback.score": 1.0,
                "overmind.feedback.user_id": "0"
            }),
            events: json!([]),
        })];

        let store = SignalStore::in_memory().unwrap();
        let runner = SignalRunner::new(source(spans), store);
        assert_eq!(runner.run_once().unwrap(), 0);
    }

    #[test]
    fn subscriptions_can_disable_or_override_thresholds() {
        let now = now_ms();
        let spans = vec![mk_span(SpanSpec {
            trace_id: "trace-slow",
            span_id: "s1",
            name: "agent.run",
            service: "svc-a",
            start_ms: now - 1_000,
            dur_ms: 2_500,
            status_code: 1,
            status_message: "",
            attrs: json!({}),
            events: json!([]),
        })];
        let store = SignalStore::in_memory().unwrap();

        // Lower slow_trace threshold to 2000ms globally.
        store
            .upsert_subscription(&SignalSubscription {
                service_name: String::new(),
                signal_type: "slow_trace".into(),
                enabled: true,
                config: json!({ "threshold_ms": 2000 }),
                updated_at_ms: now,
            })
            .unwrap();
        let runner = SignalRunner::new(source(spans.clone()), store.clone());
        assert_eq!(runner.run_once().unwrap(), 1);

        // Disable slow_trace for svc-b and verify it does not fire on svc-b.
        let spans_b = vec![mk_span(SpanSpec {
            trace_id: "trace-slow-b",
            span_id: "s2",
            name: "agent.run",
            service: "svc-b",
            start_ms: now - 1_000,
            dur_ms: 9_000,
            status_code: 1,
            status_message: "",
            attrs: json!({}),
            events: json!([]),
        })];
        store
            .upsert_subscription(&SignalSubscription {
                service_name: "svc-b".into(),
                signal_type: "slow_trace".into(),
                enabled: false,
                config: json!({}),
                updated_at_ms: now,
            })
            .unwrap();
        let runner_b = SignalRunner::new(source(spans_b), store.clone());
        assert_eq!(runner_b.run_once().unwrap(), 0);
    }

    #[test]
    fn insights_compute_status_counts_and_mark_seen() {
        let now = now_ms();
        let spans = vec![
            mk_span(SpanSpec {
                trace_id: "trace-recent",
                span_id: "s1",
                name: "agent.run",
                service: "svc-a",
                start_ms: now - 60_000,
                dur_ms: 100,
                status_code: 2,
                status_message: "database failure",
                attrs: json!({ "error.type": "DbError" }),
                events: json!([]),
            }),
            mk_span(SpanSpec {
                trace_id: "trace-old",
                span_id: "s2",
                name: "agent.run",
                service: "svc-a",
                start_ms: now - 10 * MS_PER_DAY,
                dur_ms: 100,
                status_code: 2,
                status_message: "database failure",
                attrs: json!({ "error.type": "DbError" }),
                events: json!([]),
            }),
        ];
        let store = SignalStore::in_memory().unwrap();
        let runner = SignalRunner::new(source(spans), store.clone());
        assert_eq!(runner.run_once().unwrap(), 2);

        let summary = store.insights(14, None).unwrap();
        assert_eq!(summary.total_events, 2);
        assert_eq!(summary.total_unseen, 2);
        assert_eq!(summary.insights.len(), 1);
        let ins = &summary.insights[0];
        assert_eq!(ins.signal_type, "errors");
        assert_eq!(ins.severity, SignalSeverity::High);
        assert_eq!(ins.status, "ongoing");
        assert_eq!(ins.recent_count, 1);
        assert_eq!(ins.previous_count, 1);
        assert_eq!(ins.affected_traces, 2);
        assert_eq!(ins.daily_counts.len(), 14);

        let updated = store
            .mark_seen(&[], true, Some("svc-a"), Some("errors"), now)
            .unwrap();
        assert_eq!(updated, 2);
        let summary_after = store.insights(14, None).unwrap();
        assert_eq!(summary_after.total_unseen, 0);
    }

    fn step(id: usize, trace: usize, attrs: Value) -> SpanRecord {
        mk_span(SpanSpec {
            trace_id: &format!("trace-{trace}"),
            span_id: &format!("{id:016x}"),
            name: "llm.chat",
            service: "bot",
            start_ms: now_ms() - 60_000 + id as i64,
            dur_ms: 1,
            status_code: 1,
            status_message: "",
            attrs,
            events: json!([]),
        })
    }

    #[test]
    fn a_long_conversation_counts_in_full() {
        const SPANS: usize = 20_500;
        let spans = (0..SPANS)
            .map(|id| {
                step(
                    id,
                    id / 50,
                    json!({ "gen_ai.conversation.id": "long", "gen_ai.usage.total_tokens": 1 }),
                )
            })
            .collect();
        let store = SignalStore::in_memory().unwrap();
        let runner = SignalRunner::new(source(spans), store.clone());
        runner.run_once().unwrap();

        let filter = ListEventsFilter {
            signal_type: Some("high_tokens".into()),
            ..Default::default()
        };
        let page = store.list_events(&filter, 0, 10).unwrap();
        let details = &page.events[0].details;
        assert_eq!(details.measurements["total_tokens"], json!(SPANS));
        assert_eq!(details.spans, SPANS);
        assert_eq!(details.evidence.len(), 10);
    }

    #[test]
    fn a_new_threshold_applies_to_groups_that_did_not_change() {
        let spans = (0..3)
            .map(|id| step(id, id, json!({ "gen_ai.usage.total_tokens": 100 })))
            .collect();
        let trace_store = source(spans);
        let store = SignalStore::in_memory().unwrap();
        let runner = SignalRunner::new(trace_store.clone(), store.clone());
        assert_eq!(runner.run_once().unwrap(), 0);

        store
            .upsert_subscription(&SignalSubscription {
                service_name: "bot".into(),
                signal_type: "high_tokens".into(),
                enabled: true,
                config: json!({ "threshold_tokens": 50 }),
                updated_at_ms: now_ms(),
            })
            .unwrap();
        trace_store
            .insert_spans(vec![step(
                9,
                9,
                json!({ "gen_ai.usage.total_tokens": 100 }),
            )])
            .unwrap();
        // A run without time still judges the new group, and leaves the old ones to the next.
        assert_eq!(runner.run_for(Duration::ZERO).unwrap(), 1);
        assert_eq!(runner.run_once().unwrap(), 3);
        assert_eq!(runner.run_once().unwrap(), 0);
    }
}
