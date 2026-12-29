//! Reading the telemetry store.
//!
//! A trace is looked up in `traces` first. Its row gives the time that its spans cover, and with
//! that time a query opens only the files that hold them.

mod capabilities;
mod charts;
mod connectors;
pub mod days;
mod health;
mod logs;
mod scores;
mod sessions;
pub mod spans;
mod traces;

use std::{collections::BTreeSet, fmt::Display};

use anyhow::Result;
use buffa_types::google::protobuf::Timestamp;
use duckdb::{Connection, params_from_iter, types::Value as SqlValue};
use serde::de::DeserializeOwned;
use uuid::Uuid;

pub use scores::SCORED_DAYS;
pub(crate) use scores::{TRAJECTORY, WAITING};
pub use spans::SpansAnswer;
pub(crate) use sessions::SessionList;
pub(crate) use traces::TraceList;

/// The time that some traces cover: from their earliest start to their latest.
#[derive(Debug, Clone, Copy)]
pub struct During {
    pub first_ns: i64,
    pub last_ns: i64,
}

impl During {
    /// A condition on `start_ns`. The bounds are written out, because DuckLake chooses the files
    /// before the query runs.
    pub fn condition(self) -> String {
        format!("start_ns BETWEEN {} AND {}", self.first_ns, self.last_ns)
    }

    /// The time to look for the scores of these traces in. A score has the start that its trace had
    /// then, and a span that is sent again can move it.
    pub fn of_scores(self) -> Self {
        Self { first_ns: self.first_ns - 24 * 60 * 60 * 1_000_000_000, ..self }
    }

    fn with(self, other: Self) -> Self {
        Self {
            first_ns: self.first_ns.min(other.first_ns),
            last_ns: self.last_ns.max(other.last_ns),
        }
    }
}

/// `project = '…'`, written out for the same reason.
fn of_project(project: Uuid) -> String {
    format!("project = '{project}'::UUID")
}

/// `project IN (…)`
pub fn of_projects(projects: impl IntoIterator<Item = Uuid>) -> String {
    let quoted: BTreeSet<String> =
        projects.into_iter().map(|project| format!("'{project}'::UUID")).collect();
    format!("project IN ({})", quoted.into_iter().collect::<Vec<_>>().join(", "))
}

/// A list for `unnest(?)`.
pub fn text_list(texts: impl IntoIterator<Item = impl Into<String>>) -> SqlValue {
    SqlValue::List(texts.into_iter().map(|text| SqlValue::Text(text.into())).collect())
}

/// The time that these traces cover together, or `None` when the store has none of them.
fn during(conn: &Connection, project: Uuid, trace_ids: &[String]) -> Result<Option<During>> {
    let mut which = Which::of(project);
    which.traces(trace_ids);
    let (first_ns, last_ns): (Option<i64>, Option<i64>) = conn.query_row(
        &format!("SELECT min(first_ns), max(last_ns) FROM traces WHERE {}", which.sql),
        params_from_iter(which.args),
        |row| Ok((row.get(0)?, row.get(1)?)),
    )?;
    Ok(first_ns.zip(last_ns).map(|(first_ns, last_ns)| During { first_ns, last_ns }))
}

/// The conditions of a query on one project. Texts are bound to its `?` marks. Numbers are written
/// out, because DuckLake chooses the files by them. What a request leaves out is no condition.
#[derive(Debug, Clone)]
pub(crate) struct Which {
    sql: String,
    args: Vec<SqlValue>,
}

impl Which {
    fn of(project: Uuid) -> Self {
        Self { sql: of_project(project), args: Vec::new() }
    }

    fn and(&mut self, condition: &str) {
        self.sql.push_str(" AND ");
        self.sql.push_str(condition);
    }

    fn text(&mut self, condition: &str, value: &str) {
        if !value.is_empty() {
            self.and(condition);
            self.args.push(SqlValue::Text(value.into()));
        }
    }

    fn number(&mut self, comparison: &str, value: Option<impl Display>) {
        if let Some(value) = value {
            self.and(&format!("{comparison} {value}"));
        }
    }

    fn holds(&mut self, condition: &str, wanted: Option<bool>) {
        match wanted {
            Some(true) => self.and(condition),
            Some(false) => self.and(&format!("NOT ({condition})")),
            None => {}
        }
    }

    /// Also a condition when there are no values: then nothing matches.
    fn list(&mut self, condition: &str, values: impl IntoIterator<Item = impl Into<String>>) {
        self.and(condition);
        self.args.push(text_list(values));
    }

    fn services(&mut self, names: &[String]) {
        if !names.is_empty() {
            self.list("service_name IN (SELECT unnest(?))", names);
        }
    }

    /// Finds rows of `traces` and `spans` by the short key, which is much faster to read than the
    /// ID. Two IDs of one project do not share a key by chance: it has 64 bits.
    fn traces(&mut self, trace_ids: &[String]) {
        self.list("trace_key IN (SELECT md5_number_lower(unnest(?::VARCHAR[])))", trace_ids);
    }
}

/// How a column that holds several values, one in each line, contains this one. Empty for none.
fn line(value: &str) -> String {
    if value.is_empty() { String::new() } else { format!("\n{value}\n") }
}

/// Stored JSON text as a message, or an empty one when it is not of that kind.
fn parsed<T: DeserializeOwned + Default>(text: &str) -> T {
    serde_json::from_str(text).unwrap_or_default()
}

fn timestamp(ms: i64) -> Timestamp {
    Timestamp {
        seconds: ms.div_euclid(1_000),
        nanos: (ms.rem_euclid(1_000) * 1_000_000) as i32,
        ..Default::default()
    }
}
