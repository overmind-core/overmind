//! Moves the rows of a database from before `texts` into the current layout.
//!
//! Its tables hold whole prompts, and a checkpoint that rewrites them needs memory for 2,048 at
//! once. So nothing writes to them any more: they get another name when the database opens, new
//! tables take their place, and the rows move over while the project is in use, newest first.

use std::{collections::HashSet, sync::atomic::Ordering};

use anyhow::Result;
use duckdb::{Connection, OptionalExt, Row, Transaction, params, params_from_iter};
use serde_json::Value;

use crate::{
    store::{
        EVENT_SELECT, LOG_SELECT, SIMPLE_ROOTS_UNKNOWN, SPAN_COLUMNS, SPAN_SELECT, Store,
        append_events, append_logs, append_spans, read_event, read_log, read_span,
    },
    stream::marks,
    texts::TextWriter,
};

/// Spans go first: the Console lists them.
const TABLES: [&str; 3] = ["spans", "span_events", "logs"];
/// The text to move in one transaction.
const STEP_BYTES: usize = 16 * 1024 * 1024;
const STEP_ROWS: i64 = 2_048;

const PROGRESS: &str = "
CREATE TABLE IF NOT EXISTS old_rows (
    name VARCHAR NOT NULL,
    -- The rows from here on are moved.
    moved_from BIGINT NOT NULL
);
";

fn old(table: &str) -> String {
    format!("old_{table}")
}

fn exists(conn: &Connection, table: &str) -> Result<bool> {
    let found: Option<i32> = conn
        .query_row(
            "SELECT 1 FROM information_schema.tables WHERE table_name = ?",
            [table],
            |row| row.get(0),
        )
        .optional()?;
    Ok(found.is_some())
}

fn is_out_of_memory(error: &anyhow::Error) -> bool {
    format!("{error:#}").contains("Out of Memory Error")
}

/// Renames the tables of an older layout. Call it before the tables are created. Returns whether
/// rows wait for `Store::move_old_rows`, also after a stop in between.
pub(crate) fn set_aside(conn: &Connection) -> Result<bool> {
    conn.execute_batch(PROGRESS)?;
    let is_current = exists(conn, "texts")?;
    let mut waiting = false;
    for table in TABLES {
        let name = old(table);
        if !is_current && !exists(conn, &name)? && exists(conn, table)? {
            conn.execute_batch(&format!("ALTER TABLE {table} RENAME TO {name};"))?;
        }
        waiting |= exists(conn, &name)?;
    }
    Ok(waiting)
}

/// What one step moves.
enum Rows {
    Spans(Vec<(trace_types::SpanRecord, i64)>),
    Events(Vec<trace_types::SpanEventRecord>),
    Logs(Vec<trace_types::LogEntry>),
}

fn bytes(values: &[&Value]) -> usize {
    values.iter().map(|value| value.to_string().len()).sum()
}

impl Rows {
    fn bytes(&self) -> usize {
        match self {
            Self::Spans(rows) => rows
                .iter()
                .map(|(s, _)| bytes(&[&s.attributes, &s.events, &s.links, &s.resource_attrs]))
                .sum(),
            Self::Events(rows) => rows.iter().map(|e| bytes(&[&e.attributes])).sum(),
            Self::Logs(rows) => rows.iter().map(|l| bytes(&[&l.body, &l.attributes])).sum(),
        }
    }
}

fn read_rows(conn: &Connection, table: &str, filter: &str) -> Result<Rows> {
    fn all<T>(
        conn: &Connection,
        sql: String,
        read: impl FnMut(&Row<'_>) -> duckdb::Result<T>,
    ) -> Result<Vec<T>> {
        Ok(conn
            .prepare(&sql)?
            .query_map([], read)?
            .collect::<duckdb::Result<_>>()?)
    }
    let from = format!("FROM {} WHERE {filter}", old(table));
    Ok(match table {
        "spans" => {
            let numbered: bool = conn.query_row(
                "SELECT count(*) > 0 FROM information_schema.columns
                 WHERE table_name = 'old_spans' AND column_name = 'change_seq'",
                [],
                |row| row.get(0),
            )?;
            // Workers read the spans of a first layout in the order in which they were stored.
            let change = if numbered {
                "greatest(change_seq, rowid + 1)"
            } else {
                "rowid + 1"
            };
            Rows::Spans(all(
                conn,
                format!("SELECT {SPAN_SELECT}, {change} {from}"),
                |row| Ok((read_span(row)?, row.get(SPAN_COLUMNS)?)),
            )?)
        }
        "span_events" => Rows::Events(all(conn, format!("SELECT {EVENT_SELECT} {from}"), read_event)?),
        _ => Rows::Logs(all(conn, format!("SELECT {LOG_SELECT} {from}"), read_log)?),
    })
}

/// A span that arrived again meanwhile keeps its new copy.
fn without_known(
    tx: &Transaction<'_>,
    mut spans: Vec<(trace_types::SpanRecord, i64)>,
) -> Result<Vec<(trace_types::SpanRecord, i64)>> {
    if spans.is_empty() {
        return Ok(spans);
    }
    let known: HashSet<String> = tx
        .prepare(&format!(
            "SELECT span_id FROM spans WHERE span_id IN ({})",
            marks(spans.len())
        ))?
        .query_map(
            params_from_iter(spans.iter().map(|(span, _)| &span.span_id)),
            |row| row.get(0),
        )?
        .collect::<duckdb::Result<_>>()?;
    spans.retain(|(span, _)| !known.contains(&span.span_id));
    Ok(spans)
}

impl Store {
    /// Moves the next old rows, about `rows` of them. Returns how many to ask for next, or `None`
    /// once all are moved. Ingest goes on between two calls.
    pub fn move_old_rows(&self, rows: i64) -> Result<Option<i64>> {
        let mut conn = self.writer();
        if self.is_complete() {
            return Ok(None);
        }
        if !conn.is_autocommit() {
            conn.execute_batch("ROLLBACK;")?;
        }
        for table in TABLES {
            let name = old(table);
            if !exists(&conn, &name)? {
                continue;
            }
            let moved_from: Option<i64> = conn
                .query_row(
                    "SELECT moved_from FROM old_rows WHERE name = ?",
                    [table],
                    |row| row.get(0),
                )
                .optional()?;
            let until = match moved_from {
                Some(row) => row,
                None => conn.query_row(
                    &format!("SELECT COALESCE(max(rowid) + 1, 0) FROM {name}"),
                    [],
                    |row| row.get(0),
                )?,
            };
            if until == 0 {
                conn.execute_batch(&format!(
                    "BEGIN; DROP TABLE {name}; DELETE FROM old_rows WHERE name = '{table}'; COMMIT;"
                ))?;
                continue;
            }
            return self.move_step(&mut conn, table, until, rows).map(Some);
        }
        conn.execute_batch("CHECKPOINT;")?;
        self.simple_roots
            .store(SIMPLE_ROOTS_UNKNOWN, Ordering::Release);
        self.complete.store(true, Ordering::Release);
        Ok(None)
    }

    fn move_step(&self, conn: &mut Connection, table: &str, until: i64, rows: i64) -> Result<i64> {
        // DuckDB unpacks whole blocks, so a step stays within one.
        let block = (until - 1) / STEP_ROWS * STEP_ROWS;
        let mut from = (until - rows.clamp(1, STEP_ROWS)).max(block);
        let found = match read_rows(conn, table, &format!("rowid >= {from} AND rowid < {until}")) {
            // It reads a single row without the rest of its block.
            Err(error) if is_out_of_memory(&error) => {
                from = until - 1;
                read_rows(conn, table, &format!("rowid = {from}"))?
            }
            found => found?,
        };
        let moved = until - from;
        let per_row = found.bytes() / moved as usize + 1;
        let tx = conn.transaction()?;
        let mut texts = TextWriter::new(&tx, &self.next_text)?;
        let mut latest = 0;
        match found {
            Rows::Spans(spans) => {
                let spans = without_known(&tx, spans)?;
                latest = spans.iter().map(|(_, change)| *change).max().unwrap_or(0);
                let spans = spans.iter().map(|(span, change)| (span, *change));
                append_spans(&tx, &mut texts, spans)?;
            }
            Rows::Events(events) => append_events(&tx, &mut texts, &events)?,
            Rows::Logs(logs) => append_logs(&tx, &mut texts, &logs)?,
        }
        texts.finish()?;
        tx.execute("DELETE FROM old_rows WHERE name = ?", [table])?;
        tx.execute("INSERT INTO old_rows VALUES (?, ?)", params![table, from])?;
        tx.commit()?;
        self.last_change.fetch_max(latest, Ordering::AcqRel);
        Ok(((STEP_BYTES / per_row) as i64).clamp(1, STEP_ROWS))
    }
}
