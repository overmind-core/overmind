//! Looks for the built-in signals in one group of spans: a conversation, or a trace without one.

use std::collections::BTreeMap;

use serde_json::Value;
use sha2::{Digest, Sha256};
use trace_types::SpanRecord;
use uuid::Uuid;

use crate::{
    insights::utc_day,
    model::{SignalCatalogItem, SignalEvent, SignalSubscription},
    rules::{Detector, GroupFacts, RuleHit, SignalRule, builtin_rules},
};

/// Sees the spans of one group in start order. Each service in the group is judged alone.
pub struct GroupJudge<'s> {
    key: String,
    subscriptions: &'s [SignalSubscription],
    rules: Vec<SignalRule>,
    services: BTreeMap<String, Watched>,
}

struct Watched {
    facts: GroupFacts,
    detectors: Vec<(SignalCatalogItem, Box<dyn Detector>)>,
}

impl<'s> GroupJudge<'s> {
    pub fn new(key: &str, subscriptions: &'s [SignalSubscription]) -> Self {
        Self {
            key: key.to_string(),
            subscriptions,
            rules: builtin_rules(),
            services: BTreeMap::new(),
        }
    }

    pub fn see(&mut self, span: &SpanRecord) {
        let Self { key, subscriptions, rules, services } = self;
        let watched = services.entry(span.service_name.clone()).or_insert_with_key(|service| {
            let on = rules.iter().filter_map(|rule| {
                let (enabled, params) = resolve_config(&rule.item, service, subscriptions);
                enabled.then(|| (rule.item.clone(), (rule.start)(&params)))
            });
            Watched { detectors: on.collect(), facts: GroupFacts::new(key.clone()) }
        });
        watched.facts.see(span);
        for (_, detector) in &mut watched.detectors {
            detector.see(span);
        }
    }

    /// What the spans show. The same signal of a group has the same `dedupe_key` all day.
    pub fn finish(self) -> Vec<SignalEvent> {
        let mut events = Vec::new();
        for (service, Watched { facts, detectors }) in self.services {
            for (item, detector) in detectors {
                if let Some(hit) = detector.finish(&facts) {
                    events.push(event(&service, item, &facts, hit));
                }
            }
        }
        events
    }
}

fn event(service: &str, item: SignalCatalogItem, group: &GroupFacts, hit: RuleHit) -> SignalEvent {
    let occurred_at_ms = group.occurred_at_ms();
    let trace_id = hit.details.trace_ids.first().or(group.trace_ids.first());
    let day = utc_day(occurred_at_ms);
    let identity = format!("{service}:{}:{}:{day}", item.signal_type, group.key);
    SignalEvent {
        id: Uuid::new_v4(),
        dedupe_key: Sha256::digest(identity).iter().map(|byte| format!("{byte:02x}")).collect(),
        trace_id: trace_id.cloned().unwrap_or_default(),
        conversation_id: group.key.strip_prefix("conversation:").map(Into::into),
        signal_type: item.signal_type,
        severity: item.severity,
        service_name: service.to_string(),
        message: hit.message,
        details: hit.details,
        occurred_at_ms,
        seen_at_ms: None,
    }
}

/// Whether a signal is on for a service, and its parameters. What was set for the service goes
/// before what was set for every service.
pub fn resolve_config(
    item: &SignalCatalogItem,
    service_name: &str,
    subscriptions: &[SignalSubscription],
) -> (bool, Value) {
    let set_for = |service: &str| {
        subscriptions
            .iter()
            .find(|sub| sub.service_name == service && sub.signal_type == item.signal_type)
    };
    let mut params = item.default_params.clone();
    let Some(sub) = set_for(service_name).or_else(|| set_for("")) else {
        return (item.default_enabled, params);
    };
    if let (Some(params), Some(own)) = (params.as_object_mut(), sub.config.as_object()) {
        params.extend(own.clone());
    }
    (sub.enabled, params)
}
