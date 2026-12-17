//! Moves the rows of a database from before `texts` into the current layout.
//!
//! Its tables hold whole prompts, and a checkpoint that rewrites them needs memory for 2,048 at
//! once. So nothing writes to them any more: they get another name when the database opens, new
//! tables take their place, and the rows move over while the project is in use, newest first.

use std::{
    collections::HashSet,
    ops::Range,
    sync::{MutexGuard, atomic::Ordering},
};

use anyhow::Result;
use duckdb::{
    Connection, OptionalExt, Row, Transaction, params, params_from_iter, types::Value as SqlValue,
};

use crate::{
    store::{
        EVENT_SELECT, LOG_SELECT, SIMPLE_ROOTS_UNKNOWN, SPAN_COLUMNS, SPAN_SELECT, Store,
        append_events, append_logs, append_spans, known_span_ids, read_event, read_log, read_span,
    },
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
-- Spans that arrived again before their old row moved. Their old events stay behind.
CREATE TABLE IF NOT EXISTS old_replaced (span_id VARCHAR NOT NULL);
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
        if exists(conn, &name)? {
            // It also keeps DuckDB from numbering the rows again, which it does after deletes in a
            // table without an index.
            conn.execute_batch(&format!(
                "CREATE INDEX IF NOT EXISTS {name}_key ON {name} ({});",
                key(table)
            ))?;
            waiting = true;
        }
    }
    Ok(waiting)
}

/// What one step moves.
enum Rows {
    Spans(Vec<(trace_types::SpanRecord, i64)>),
    Events(Vec<trace_types::SpanEventRecord>),
    Logs(Vec<trace_types::LogEntry>),
}

/// Reads the rows that `filter` finds and that are in `wanted`.
fn read_rows(
    conn: &Connection,
    table: &str,
    filter: &str,
    value: Option<SqlValue>,
    wanted: Range<i64>,
) -> Result<Rows> {
    let all = |columns: &str| format!("SELECT {columns}, rowid FROM {} WHERE {filter}", old(table));
    fn rows<T>(
        conn: &Connection,
        sql: &str,
        value: Option<SqlValue>,
        wanted: Range<i64>,
        id_column: usize,
        mut read: impl FnMut(&Row<'_>) -> duckdb::Result<T>,
    ) -> Result<Vec<T>> {
        let mut stmt = conn.prepare(sql)?;
        let mut found = stmt.query(params_from_iter(value))?;
        let mut out = Vec::new();
        while let Some(row) = found.next()? {
            if wanted.contains(&row.get(id_column)?) {
                out.push(read(row)?);
            }
        }
        Ok(out)
    }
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
            let sql = all(&format!("{SPAN_SELECT}, {change}"));
            Rows::Spans(rows(conn, &sql, value, wanted, SPAN_COLUMNS + 1, |row| {
                Ok((read_span(row)?, row.get(SPAN_COLUMNS)?))
            })?)
        }
        "span_events" => Rows::Events(rows(conn, &all(EVENT_SELECT), value, wanted, 8, read_event)?),
        _ => Rows::Logs(rows(conn, &all(LOG_SELECT), value, wanted, 13, read_log)?),
    })
}

/// A span that arrived again meanwhile keeps its new copy.
fn without_known(
    tx: &Transaction<'_>,
    mut spans: Vec<(trace_types::SpanRecord, i64)>,
) -> Result<Vec<(trace_types::SpanRecord, i64)>> {
    let known = known_span_ids(tx, spans.iter().map(|(span, _)| &span.span_id))?;
    for span_id in &known {
        tx.execute("INSERT INTO old_replaced VALUES (?)", [span_id])?;
    }
    spans.retain(|(span, _)| !known.contains(&span.span_id));
    Ok(spans)
}

fn without_replaced(
    tx: &Transaction<'_>,
    mut events: Vec<trace_types::SpanEventRecord>,
) -> Result<Vec<trace_types::SpanEventRecord>> {
    let replaced: HashSet<String> = tx
        .prepare("SELECT span_id FROM old_replaced")?
        .query_map([], |row| row.get(0))?
        .collect::<duckdb::Result<_>>()?;
    events.retain(|event| !replaced.contains(&event.span_id));
    Ok(events)
}

/// The column by which a single row of an old table is found.
fn key(table: &str) -> &'static str {
    if table == "logs" { "time_ns" } else { "span_id" }
}

/// Reads one row through an index. A row number makes DuckDB unpack the 2,048 rows around it, and
/// their texts together can be larger than any memory limit. An index makes it fetch the row alone.
fn read_one(conn: &Connection, table: &str, row: i64) -> Result<Rows> {
    let (name, key) = (old(table), key(table));
    let value: SqlValue = conn.query_row(
        &format!("SELECT {key} FROM {name} WHERE rowid = {row}"),
        [],
        |found| found.get(0),
    )?;
    read_rows(conn, table, &format!("{key} = ?"), Some(value), row..row + 1)
}

/// What a mover knows about the block of rows that it is at.
#[derive(Default)]
pub struct Steps {
    block: Option<i64>,
    /// The length of each row's texts, or `None` when the block is too large to unpack.
    sizes: Option<Vec<usize>>,
}

/// The length of the texts of each row of the block from `start` on.
fn sizes(conn: &Connection, table: &str, start: i64) -> Result<Vec<usize>> {
    let columns: &[&str] = match table {
        "spans" => &["attributes", "events", "links", "resource_attrs", "status_message"],
        "span_events" => &["attributes"],
        _ => &["body", "attributes", "resource_attrs"],
    };
    let mut sizes = vec![0; STEP_ROWS as usize];
    // One column at a time needs the least memory.
    for column in columns {
        let mut stmt = conn.prepare(&format!(
            "SELECT rowid, COALESCE(strlen({column}::VARCHAR), 0) FROM {}
             WHERE rowid >= {start} AND rowid < {}",
            old(table),
            start + STEP_ROWS
        ))?;
        let mut rows = stmt.query([])?;
        while let Some(row) = rows.next()? {
            sizes[(row.get::<_, i64>(0)? - start) as usize] += row.get::<_, i64>(1)? as usize;
        }
    }
    Ok(sizes)
}

impl Store {
    /// Moves the next old rows. Returns whether more are left. Only one mover may work on a
    /// database at a time; ingest goes on meanwhile.
    pub fn move_old_rows(&self, steps: &mut Steps) -> Result<bool> {
        if self.is_complete() {
            return Ok(false);
        }
        // Nothing else writes to the old tables, so reading them needs no lock.
        let reader = self.reader()?;
        for table in TABLES {
            let name = old(table);
            if !exists(&reader, &name)? {
                continue;
            }
            let moved_from: Option<i64> = reader
                .query_row(
                    "SELECT moved_from FROM old_rows WHERE name = ?",
                    [table],
                    |row| row.get(0),
                )
                .optional()?;
            let until = match moved_from {
                Some(row) => row,
                None => reader.query_row(
                    &format!("SELECT COALESCE(max(rowid) + 1, 0) FROM {name}"),
                    [],
                    |row| row.get(0),
                )?,
            };
            if until > 0 {
                self.move_step(&reader, table, until, steps)?;
                return Ok(true);
            }
            *steps = Steps::default();
            self.idle_writer()?.execute_batch(&format!(
                "BEGIN; DROP TABLE {name}; DELETE FROM old_rows WHERE name = '{table}'; COMMIT;"
            ))?;
        }
        let conn = self.idle_writer()?;
        conn.execute_batch("DELETE FROM old_replaced; CHECKPOINT;")?;
        self.simple_roots
            .store(SIMPLE_ROOTS_UNKNOWN, Ordering::Release);
        self.complete.store(true, Ordering::Release);
        Ok(false)
    }

    /// The writer, without the transaction that a failure may have left open.
    fn idle_writer(&self) -> Result<MutexGuard<'_, Connection>> {
        let conn = self.writer();
        if !conn.is_autocommit() {
            conn.execute_batch("ROLLBACK;")?;
        }
        Ok(conn)
    }

    fn move_step(
        &self,
        reader: &Connection,
        table: &str,
        until: i64,
        steps: &mut Steps,
    ) -> Result<()> {
        // DuckDB unpacks whole blocks, so a step stays within one.
        let block = (until - 1) / STEP_ROWS * STEP_ROWS;
        let too_large = |error: anyhow::Error| {
            if !is_out_of_memory(&error) {
                return Err(error);
            }
            tracing::info!(table, block, "reading large old rows one by one");
            Ok(())
        };
        if steps.block != Some(block) {
            steps.sizes = match sizes(reader, table, block) {
                Ok(sizes) => Some(sizes),
                Err(error) => too_large(error).map(|()| None)?,
            };
            steps.block = Some(block);
        }
        let mut from = until - 1;
        let mut found = None;
        if let Some(sizes) = &steps.sizes {
            let mut bytes = 0;
            while from > block {
                bytes += sizes[(from - block) as usize];
                if bytes + sizes[(from - 1 - block) as usize] > STEP_BYTES {
                    break;
                }
                from -= 1;
            }
            let range = format!("rowid >= {from} AND rowid < {until}");
            match read_rows(reader, table, &range, None, from..until) {
                Ok(rows) => found = Some(rows),
                Err(error) => {
                    too_large(error)?;
                    steps.sizes = None;
                    from = until - 1;
                }
            }
        }
        let found = match found {
            Some(found) => found,
            None => read_one(reader, table, from)?,
        };

        let mut conn = self.idle_writer()?;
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
            Rows::Events(events) => {
                append_events(&tx, &mut texts, &without_replaced(&tx, events)?)?;
            }
            Rows::Logs(logs) => append_logs(&tx, &mut texts, &logs)?,
        }
        texts.finish()?;
        tx.execute("DELETE FROM old_rows WHERE name = ?", [table])?;
        tx.execute("INSERT INTO old_rows VALUES (?, ?)", params![table, from])?;
        tx.commit()?;
        self.last_change.fetch_max(latest, Ordering::AcqRel);
        Ok(())
    }
}
