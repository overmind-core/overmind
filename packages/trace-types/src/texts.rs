//! Keeps long texts out of the rows they belong to.
//!
//! DuckDB unpacks 2,048 rows of a column together, so a query over rows that hold whole prompts
//! needs memory for 2,048 prompts, and so does a checkpoint. A long text is therefore stored in
//! the `texts` table in parts of a fixed size, and its place in the row names it.

use std::{
    borrow::Cow,
    collections::HashMap,
    sync::atomic::{AtomicI64, Ordering},
};

use anyhow::{Context, Result};
use duckdb::{Appender, Connection, Transaction, params};
use serde_json::{Map, Value, json};
use crate::{LogEntry, SpanEventRecord, SpanRecord, short_values};

pub const SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS texts (
    id BIGINT NOT NULL,
    part INTEGER NOT NULL,
    -- The span whose row names the text, which goes with it. A score's text has none.
    span_id VARCHAR,
    body VARCHAR NOT NULL
);
";

/// A column with more text than this keeps only short values.
const ROW_BYTES: usize = 8 * 1024;
/// 2,048 of these are 32 MB, which fits several times in the least memory a project gets.
const PART_BYTES: usize = 16 * 1024;
/// Texts read together, unless one alone is longer.
const READ_BYTES: i64 = 4 * 1024 * 1024;
/// `{"$text": [id, bytes]}` in a row stands for a text that is stored apart.
const TEXT: &str = "$text";
/// In an object it names the text with the rest of its values, and the order of all its keys.
const REST: &str = "$rest";
const TEXT_START: &str = "{\"$text\":";

fn place(value: &Value) -> Option<(i64, i64)> {
    let pair = value.as_array()?;
    Some((pair.first()?.as_i64()?, pair.get(1)?.as_i64()?))
}

/// The text that `value` names.
fn reference(value: &Value) -> Option<(i64, i64)> {
    let object = value.as_object()?;
    object.get(TEXT).or_else(|| object.get(REST)).and_then(place)
}

/// The longest start of `text` with at most `bytes` bytes.
fn head(text: &str, bytes: usize) -> &str {
    let mut end = bytes.min(text.len());
    while !text.is_char_boundary(end) {
        end -= 1;
    }
    &text[..end]
}

/// Where a writer takes the IDs of new texts from. Two writers of one database count in opposite
/// directions, so that they never take the same ID.
pub struct TextIds {
    next: AtomicI64,
    step: i64,
}

impl TextIds {
    /// IDs from 1 up.
    pub fn up(conn: &Connection) -> Result<Self> {
        let last: i64 = conn.query_row("SELECT COALESCE(max(id), 0) FROM texts", [], |r| r.get(0))?;
        Ok(Self { next: AtomicI64::new(last.max(0) + 1), step: 1 })
    }

    /// IDs from -1 down.
    pub fn down(conn: &Connection) -> Result<Self> {
        let last: i64 = conn.query_row("SELECT COALESCE(min(id), 0) FROM texts", [], |r| r.get(0))?;
        Ok(Self { next: AtomicI64::new(last.min(0) - 1), step: -1 })
    }

    fn take(&self) -> i64 {
        self.next.fetch_add(self.step, Ordering::Relaxed)
    }
}

/// Stores the long texts of one transaction's rows.
pub struct TextWriter<'a> {
    appender: Appender<'a>,
    ids: &'a TextIds,
}

impl<'a> TextWriter<'a> {
    pub fn new(tx: &'a Transaction<'_>, ids: &'a TextIds) -> Result<Self> {
        Ok(Self {
            appender: tx.appender("texts")?,
            ids,
        })
    }

    /// Stores `text` apart and returns its place.
    fn put(&mut self, span_id: Option<&str>, text: &str) -> Result<Value> {
        let id = self.ids.take();
        let (mut rest, mut part) = (text, 0);
        while !rest.is_empty() {
            let body = head(rest, PART_BYTES);
            self.appender.append_row(params![id, part, span_id, body])?;
            rest = &rest[body.len()..];
            part += 1;
        }
        Ok(json!([id, text.len()]))
    }

    /// The JSON text for a row: `value`, or for a long one what is left of it. An object keeps
    /// short values, so that a query can still read them.
    pub fn row_text(&mut self, span_id: Option<&str>, value: &Value) -> Result<String> {
        let Some(object) = value.as_object() else {
            return self.whole_text(span_id, value);
        };
        let text = value.to_string();
        let is_reserved = object.contains_key(TEXT) || object.contains_key(REST);
        if text.len() <= ROW_BYTES && !is_reserved {
            return Ok(text);
        }
        let mut kept = short_values(object);
        kept.retain(|key, _| key != TEXT && key != REST);
        let keys: Vec<&String> = object.keys().collect();
        let rest: Map<String, Value> = object
            .iter()
            .filter(|(key, _)| !kept.contains_key(*key))
            .map(|(key, value)| (key.clone(), value.clone()))
            .collect();
        let rest = self.put(span_id, &json!([keys, rest]).to_string())?;
        kept.insert(REST.into(), rest);
        Ok(Value::Object(kept).to_string())
    }

    /// The JSON text for a row that keeps nothing of a long value.
    pub fn whole_text(&mut self, span_id: Option<&str>, value: &Value) -> Result<String> {
        let text = value.to_string();
        if text.len() <= ROW_BYTES && reference(value).is_none() {
            return Ok(text);
        }
        Ok(json!({ TEXT: self.put(span_id, &text)? }).to_string())
    }

    /// As `whole_text`, for a column of plain text.
    pub fn plain_text<'s>(&mut self, span_id: Option<&str>, text: &'s str) -> Result<Cow<'s, str>> {
        if text.len() <= ROW_BYTES && !text.starts_with(TEXT_START) {
            return Ok(text.into());
        }
        let whole = Value::from(text).to_string();
        Ok(json!({ TEXT: self.put(span_id, &whole)? }).to_string().into())
    }

    pub fn finish(mut self) -> Result<()> {
        Ok(self.appender.flush()?)
    }
}

/// The text that a column of plain text names, if it names one.
pub fn plain_place(text: &str) -> Option<i64> {
    text.starts_with(TEXT_START)
        .then(|| serde_json::from_str::<Value>(text).ok())
        .flatten()
        .and_then(|value| reference(&value))
        .map(|(id, _)| id)
}

/// Puts the texts that were stored apart back into `values`.
fn restore(conn: &Connection, values: &mut [&mut Value]) -> Result<()> {
    let mut wanted: Vec<(i64, i64)> = values.iter().filter_map(|v| reference(v)).collect();
    if wanted.is_empty() {
        return Ok(());
    }
    wanted.sort_unstable();
    let mut texts = read(conn, &wanted)?;
    for value in values {
        let Some((id, _)) = reference(value) else {
            continue;
        };
        let text = texts.remove(&id).with_context(|| format!("text {id} is missing"))?;
        let text = serde_json::from_str(&text).with_context(|| format!("reading text {id}"))?;
        match value.as_object_mut() {
            Some(kept) if kept.contains_key(REST) => {
                let (keys, mut rest): (Vec<String>, Map<String, Value>) =
                    serde_json::from_value(text)?;
                let mut kept = std::mem::take(kept);
                kept.shift_remove(REST);
                // A change to the row can have removed or added a value.
                let mut whole: Map<String, Value> = keys
                    .into_iter()
                    .filter_map(|key| {
                        let value = kept.shift_remove(&key).or_else(|| rest.remove(&key))?;
                        Some((key, value))
                    })
                    .collect();
                whole.extend(kept);
                **value = Value::Object(whole);
            }
            _ => **value = text,
        }
    }
    Ok(())
}

/// Puts texts from a column of plain text back.
pub fn restore_plain<'s>(
    conn: &Connection,
    texts: impl IntoIterator<Item = &'s mut String>,
) -> Result<()> {
    let mut texts: Vec<(&mut String, Value)> = texts
        .into_iter()
        .filter(|text| text.starts_with(TEXT_START))
        .map(|text| {
            let named = serde_json::from_str(text).unwrap_or_default();
            (text, named)
        })
        .collect();
    let mut values: Vec<&mut Value> = texts.iter_mut().map(|(_, value)| value).collect();
    restore(conn, &mut values)?;
    for (text, value) in texts {
        if let Value::String(whole) = value {
            *text = whole;
        }
    }
    Ok(())
}

/// The texts by ID. `wanted` is in ascending order, which is how they are stored.
fn read(conn: &Connection, wanted: &[(i64, i64)]) -> Result<HashMap<i64, String>> {
    let mut texts: HashMap<i64, String> = HashMap::with_capacity(wanted.len());
    let mut rest = wanted;
    while let Some((first, bytes)) = rest.first() {
        let mut held = *bytes;
        // Only neighbours, so that a query reads no text that nobody asked for.
        let more = rest
            .windows(2)
            .take_while(|pair| {
                held += pair[1].1;
                pair[1].0 == pair[0].0 + 1 && held <= READ_BYTES
            })
            .count();
        let (run, next) = rest.split_at(more + 1);
        rest = next;
        let mut parts: Vec<(i64, i32, String)> = conn
            .prepare(&format!(
                "SELECT id, part, body FROM texts WHERE id BETWEEN {first} AND {}",
                run[more].0
            ))?
            .query_map([], |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)))?
            .collect::<duckdb::Result<_>>()?;
        parts.sort_unstable_by_key(|(id, part, _)| (*id, *part));
        for (id, _, body) in parts {
            texts.entry(id).or_default().push_str(&body);
        }
    }
    Ok(texts)
}

pub fn restore_spans<'s>(
    conn: &Connection,
    spans: impl IntoIterator<Item = &'s mut SpanRecord>,
) -> Result<()> {
    let mut spans: Vec<&mut SpanRecord> = spans.into_iter().collect();
    let mut values: Vec<&mut Value> = Vec::with_capacity(spans.len() * 4);
    for span in &mut spans {
        let span = &mut **span;
        values.extend([
            &mut span.attributes,
            &mut span.events,
            &mut span.links,
            &mut span.resource_attrs,
        ]);
    }
    restore(conn, &mut values)?;
    restore_plain(conn, spans.into_iter().map(|span| &mut span.status_message))
}

pub fn restore_events(conn: &Connection, events: &mut [SpanEventRecord]) -> Result<()> {
    let mut values: Vec<&mut Value> = events.iter_mut().map(|e| &mut e.attributes).collect();
    restore(conn, &mut values)
}

pub fn restore_logs(conn: &Connection, logs: &mut [LogEntry]) -> Result<()> {
    let mut values: Vec<&mut Value> = Vec::with_capacity(logs.len() * 3);
    for log in logs {
        values.extend([&mut log.body, &mut log.attributes, &mut log.resource_attrs]);
    }
    restore(conn, &mut values)
}
