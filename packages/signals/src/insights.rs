//! What the events of some days add up to.

use std::{
    cmp::Reverse,
    collections::{BTreeMap, HashMap, HashSet},
};

use chrono::{DateTime, Days, NaiveDate, NaiveTime, Utc};

use crate::{
    model::{DailyCount, SignalInsight, SignalSeverity},
    rules,
};

/// What the insights read of an event.
#[derive(Debug, Clone)]
pub struct EventFacts {
    pub signal_type: String,
    pub severity: SignalSeverity,
    pub occurred_at_ms: i64,
    pub seen: bool,
    pub trace_ids: Vec<String>,
    /// What its first piece of evidence says.
    pub cause: String,
}

#[derive(Debug, Clone)]
pub struct InsightsSummary {
    pub insights: Vec<SignalInsight>,
    pub total_events: i64,
    pub total_unseen: i64,
    pub daily_counts: Vec<DailyCount>,
}

/// Whole UTC days that end today. Their later half is compared with the earlier one.
#[derive(Debug, Clone, Copy)]
pub struct Window {
    days: u64,
    first: NaiveDate,
    recent: NaiveDate,
}

impl Window {
    /// The last `days` days, or 30 when none are asked for.
    pub fn last(days: i32) -> Self {
        let days = if days <= 0 { 30 } else { days.min(365) as u64 };
        let today = Utc::now().date_naive();
        let back_to = |days: u64| today - Days::new(days - 1);
        Self { days, first: back_to(days), recent: back_to((days / 2).max(1)) }
    }

    pub fn since_ms(&self) -> i64 {
        midnight_ms(self.first)
    }

    fn per_day<'e>(&self, events: impl Iterator<Item = &'e EventFacts>) -> Vec<DailyCount> {
        let day = |n| (self.first + Days::new(n)).to_string();
        let mut counts: BTreeMap<String, i64> = (0..self.days).map(|n| (day(n), 0)).collect();
        for event in events {
            if let Some(count) = counts.get_mut(&utc_day(event.occurred_at_ms)) {
                *count += 1;
            }
        }
        counts.into_iter().map(|(date, count)| DailyCount { date, count }).collect()
    }
}

fn midnight_ms(day: NaiveDate) -> i64 {
    day.and_time(NaiveTime::MIN).and_utc().timestamp_millis()
}

pub(crate) fn utc_day(ms: i64) -> String {
    DateTime::from_timestamp_millis(ms).unwrap_or_default().date_naive().to_string()
}

pub fn insights(window: Window, events: &[EventFacts]) -> InsightsSummary {
    let mut by_type: HashMap<&str, Vec<&EventFacts>> = HashMap::new();
    for event in events {
        by_type.entry(&event.signal_type).or_default().push(event);
    }
    let mut insights: Vec<SignalInsight> =
        by_type.into_iter().map(|(signal, events)| insight(window, signal, &events)).collect();
    insights.sort_by(|a, b| {
        let first = |i: &SignalInsight| Reverse((i.severity.rank(), i.unseen_count, i.total_count));
        first(a).cmp(&first(b)).then_with(|| a.signal_type.cmp(&b.signal_type))
    });
    InsightsSummary {
        insights,
        total_events: events.len() as i64,
        total_unseen: events.iter().filter(|event| !event.seen).count() as i64,
        daily_counts: window.per_day(events.iter()),
    }
}

fn insight(window: Window, signal_type: &str, events: &[&EventFacts]) -> SignalInsight {
    let recent_ms = midnight_ms(window.recent);
    let recent = events.iter().filter(|event| event.occurred_at_ms >= recent_ms).count() as i64;
    let previous = events.len() as i64 - recent;
    let traces: HashSet<&String> = events.iter().flat_map(|event| &event.trace_ids).collect();
    let mut causes: HashMap<&str, usize> = HashMap::new();
    for event in events {
        *causes.entry(&event.cause).or_default() += 1;
    }
    let mut causes: Vec<(&str, usize)> = causes.into_iter().collect();
    causes.sort_by_key(|(cause, count)| (Reverse(*count), *cause));
    let known = rules::catalog_item(signal_type);
    let (title, category, severity, remedy) = match known {
        Some(item) => (item.title, item.category, item.severity, item.remedy),
        None => (signal_type.into(), String::new(), events[0].severity, String::new()),
    };
    SignalInsight {
        signal_type: signal_type.into(),
        title,
        category,
        severity,
        status: trend(recent, previous).into(),
        total_count: events.len() as i64,
        unseen_count: events.iter().filter(|event| !event.seen).count() as i64,
        recent_count: recent,
        previous_count: previous,
        affected_traces: traces.len() as i64,
        remedy,
        top_causes: causes.into_iter().take(3).map(|(cause, _)| cause.into()).collect(),
        daily_counts: window.per_day(events.iter().copied()),
    }
}

fn trend(recent: i64, previous: i64) -> &'static str {
    match recent.cmp(&previous) {
        _ if previous == 0 && recent > 0 => "new",
        std::cmp::Ordering::Greater => "rising",
        std::cmp::Ordering::Less => "falling",
        std::cmp::Ordering::Equal => "ongoing",
    }
}
