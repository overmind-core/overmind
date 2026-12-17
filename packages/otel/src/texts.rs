//! Keeps long texts out of the rows they belong to.
//!
//! DuckDB unpacks 2,048 rows of a column together, so a query over rows that hold whole prompts
//! needs memory for 2,048 prompts, and so does a checkpoint. A long text is therefore stored in
//! the `texts` table in parts of a fixed size, and its place in the row names it.

use std::{
    collections::HashMap,
    sync::atomic::{AtomicI64, Ordering},
};

use anyhow::{Context, Result};
use duckdb::{Appender, Connection, Transaction, params};
use serde_json::{Value, json};
use trace_types::{LogEntry, SpanEventRecord, SpanRecord, is_label};

pub(crate) const SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS texts (
    id BIGINT NOT NULL,
    part INTEGER NOT NULL,
    -- The span that goes together with the text.
    span_id VARCHAR,
    body VARCHAR NOT NULL
);
";

/// A JSON column with more text than this gives up its long values.
const ROW_BYTES: usize = 8 * 1024;
/// 2,048 of these are 32 MB, which fits several times in the least memory a project gets.
const PART_BYTES: usize = 16 * 1024;
/// Texts read together, unless one alone is longer.
const READ_BYTES: i64 = 4 * 1024 * 1024;
const REFERENCE: &str = "$text";
/// Where a span's attributes name its status message when that is long.
const STATUS_MESSAGE: &str = "$status_message";

/// `{"$text": [id, bytes]}` stands for a text that is stored apart.
fn reference(value: &Value) -> Option<(i64, i64)> {
    let object = value.as_object().filter(|object| object.len() == 1)?;
    let pair = object.get(REFERENCE)?.as_array()?;
    Some((pair.first()?.as_i64()?, pair.get(1)?.as_i64()?))
}

/// The longest start of `text` with at most `bytes` bytes.
fn head(text: &str, bytes: usize) -> &str {
    let mut end = bytes.min(text.len());
    while !text.is_char_boundary(end) {
        end -= 1;
    }
    &text[..end]
}

/// Stores the long texts of one transaction's rows.
pub(crate) struct TextWriter<'a> {
    appender: Appender<'a>,
    next: &'a AtomicI64,
}

impl<'a> TextWriter<'a> {
    pub fn new(tx: &'a Transaction<'_>, next: &'a AtomicI64) -> Result<Self> {
        Ok(Self {
            appender: tx.appender("texts")?,
            next,
        })
    }

    fn put(&mut self, span_id: Option<&str>, text: &str) -> Result<Value> {
        let id = self.next.fetch_add(1, Ordering::Relaxed);
        let (mut rest, mut part) = (text, 0);
        while !rest.is_empty() {
            let body = head(rest, PART_BYTES);
            self.appender.append_row(params![id, part, span_id, body])?;
            rest = &rest[body.len()..];
            part += 1;
        }
        Ok(json!({ REFERENCE: [id, text.len()] }))
    }

    /// The JSON text for a row: `value`, or for a long one what is left of it. An object keeps its
    /// short values, so that a query can still read them.
    pub fn row_text(&mut self, span_id: Option<&str>, value: &Value) -> Result<String> {
        let text = value.to_string();
        // A value that looks like a reference is stored apart too, so that it comes back as sent.
        let is_taken = |value: &Value| value.get(REFERENCE).is_some();
        let Some(object) = value.as_object().filter(|object| !is_taken(value) && !object.is_empty())
        else {
            if text.len() <= ROW_BYTES && !is_taken(value) {
                return Ok(text);
            }
            return Ok(self.put(span_id, &text)?.to_string());
        };
        let is_long = text.len() > ROW_BYTES;
        if !is_long && !object.values().any(is_taken) {
            return Ok(text);
        }
        let mut kept = serde_json::Map::with_capacity(object.len());
        for (key, value) in object {
            let kept_value = if is_taken(value) || (is_long && !is_label(value)) {
                self.put(span_id, &value.to_string())?
            } else {
                value.clone()
            };
            kept.insert(key.clone(), kept_value);
        }
        Ok(Value::Object(kept).to_string())
    }

    /// The attributes and the status message for the row of `span`.
    pub fn span_texts<'s>(&mut self, span: &'s SpanRecord) -> Result<(String, &'s str)> {
        let attributes = self.row_text(Some(&span.span_id), &span.attributes)?;
        if span.status_message.len() <= ROW_BYTES {
            return Ok((attributes, &span.status_message));
        }
        let mut row: Value = serde_json::from_str(&attributes)?;
        let message = Value::String(span.status_message.clone()).to_string();
        let whole = self.put(Some(&span.span_id), &message)?;
        match row.as_object_mut() {
            Some(row) => row.insert(STATUS_MESSAGE.into(), whole),
            None => return Ok((attributes, &span.status_message)),
        };
        Ok((row.to_string(), head(&span.status_message, ROW_BYTES)))
    }

    pub fn finish(mut self) -> Result<()> {
        Ok(self.appender.flush()?)
    }
}

/// Puts the texts that were stored apart back into `values`.
fn restore(conn: &Connection, values: &mut [&mut Value]) -> Result<()> {
    let mut wanted = Vec::new();
    for value in values.iter() {
        match reference(value) {
            Some(found) => wanted.push(found),
            None => wanted.extend(
                value
                    .as_object()
                    .into_iter()
                    .flatten()
                    .filter_map(|(_, value)| reference(value)),
            ),
        }
    }
    if wanted.is_empty() {
        return Ok(());
    }
    wanted.sort_unstable();
    let mut texts = read(conn, &wanted)?;
    let mut put_back = |value: &mut Value| -> Result<bool> {
        let Some((id, _)) = reference(value) else {
            return Ok(false);
        };
        // Missing when the span was deleted between the two reads.
        let text = texts.remove(&id).unwrap_or_else(|| "null".into());
        *value = serde_json::from_str(&text).with_context(|| format!("reading text {id}"))?;
        Ok(true)
    };
    for value in values {
        if !put_back(value)?
            && let Some(object) = value.as_object_mut()
        {
            for value in object.values_mut() {
                put_back(value)?;
            }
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

pub(crate) fn restore_spans<'s>(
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
    for span in spans {
        if span.status_message.len() > ROW_BYTES - 4
            && let Some(object) = span.attributes.as_object_mut()
            && let Some(Value::String(message)) = object.shift_remove(STATUS_MESSAGE)
        {
            span.status_message = message;
        }
    }
    Ok(())
}

pub(crate) fn restore_events(conn: &Connection, events: &mut [SpanEventRecord]) -> Result<()> {
    let mut values: Vec<&mut Value> = events.iter_mut().map(|e| &mut e.attributes).collect();
    restore(conn, &mut values)
}

pub(crate) fn restore_logs(conn: &Connection, logs: &mut [LogEntry]) -> Result<()> {
    let mut values: Vec<&mut Value> = Vec::with_capacity(logs.len() * 3);
    for log in logs {
        values.extend([&mut log.body, &mut log.attributes, &mut log.resource_attrs]);
    }
    restore(conn, &mut values)
}
