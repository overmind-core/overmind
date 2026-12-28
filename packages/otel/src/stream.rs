//! Reads spans for the background workers: what changed, and the spans themselves a few at a time.

use std::{collections::HashMap, ops::ControlFlow, sync::atomic::Ordering};

use anyhow::Result;
use duckdb::{Connection, params, params_from_iter, types::Value as SqlValue};

use trace_types::{
    Change, ScoreCandidate, SpanKey, SpanRecord, SpanRef, SpanSource,
};

use trace_types::texts::restore_spans;

use crate::{
    store::{SPAN_COLUMNS, SPAN_SELECT, Store, TraceScoreRow, read_span},
};

const BATCH_SPANS: usize = 512;
/// JSON text per batch. A parsed span takes several times its text, and one span can be as large
/// as a whole export, which then travels alone.
const BATCH_BYTES: i64 = 4 * 1024 * 1024;

/// DuckDB reads every row between the first and the last one that a query asks for, in vectors of
/// this size.
const ROWS_READ_TOGETHER: i64 = 2_048;

/// Consecutive items within the batch limits.
fn batches<T>(items: &[T], bytes: impl Fn(&T) -> i64) -> Vec<&[T]> {
    let mut out = Vec::new();
    let (mut start, mut held) = (0, 0);
    for (index, item) in items.iter().enumerate() {
        let size = bytes(item);
        if index > start && (index - start == BATCH_SPANS || held + size > BATCH_BYTES) {
            out.push(&items[start..index]);
            (start, held) = (index, 0);
        }
        held += size;
    }
    if start < items.len() {
        out.push(&items[start..]);
    }
    out
}

pub enum ReadIds {
    Traces(Vec<String>),
    Spans(Vec<String>),
}

pub struct WholeSpans {
    pub spans: Vec<SpanRecord>,
    pub scores: Vec<TraceScoreRow>,
    /// How many of the IDs, from the first one on, the spans and scores cover.
    pub ids_read: usize,
}

pub(crate) fn marks(count: usize) -> String {
    vec!["?"; count].join(", ")
}

fn column(key: SpanKey) -> &'static str {
    match key {
        SpanKey::Trace => "trace_id",
        SpanKey::Group => "group_key",
    }
}

/// Hands over the spans in the order of `refs`, and returns how many it did not find.
fn read_refs(
    conn: &Connection,
    refs: &[SpanRef],
    visit: &mut dyn FnMut(SpanRecord) -> ControlFlow<()>,
) -> Result<usize> {
    let mut missing = 0;
    for batch in batches(refs, |span| span.bytes) {
        let mut rows: Vec<i64> = batch.iter().map(|span| span.row).collect();
        rows.sort_unstable();
        let mut found: HashMap<i64, SpanRecord> = HashMap::with_capacity(rows.len());
        for run in rows.chunk_by(|a, b| b - a < ROWS_READ_TOGETHER) {
            let mut stmt = conn.prepare(&format!(
                "SELECT {SPAN_SELECT}, rowid FROM spans WHERE rowid IN ({})",
                marks(run.len())
            ))?;
            let read = stmt.query_map(params_from_iter(run), |row| {
                Ok((row.get(SPAN_COLUMNS)?, read_span(row)?))
            })?;
            for item in read {
                let (row, span) = item?;
                found.insert(row, span);
            }
        }
        restore_spans(conn, found.values_mut())?;
        for wanted in batch {
            let Some(span) = found
                .remove(&wanted.row)
                .filter(|span| span.span_id == wanted.span_id)
            else {
                missing += 1;
                continue;
            };
            if visit(span).is_break() {
                return Ok(missing);
            }
        }
    }
    Ok(missing)
}

impl Store {
    /// Hands over the spans in the order of `refs`. One that was replaced, moved or deleted since is
    /// left out.
    pub fn visit_spans(
        &self,
        refs: &[SpanRef],
        visit: &mut dyn FnMut(SpanRecord) -> ControlFlow<()>,
    ) -> Result<()> {
        let conn = self.reader()?;
        read_refs(&*conn.unchecked_transaction()?, refs, visit)?;
        Ok(())
    }

    /// The whole spans of `ids`, in the order of the IDs, until they hold `max_bytes` of text. The
    /// first ID always counts, however large it is.
    pub fn read_spans(&self, ids: &ReadIds, max_bytes: i64) -> Result<WholeSpans> {
        let (column, ids, with_scores) = match ids {
            ReadIds::Traces(ids) => ("trace_id", ids, true),
            ReadIds::Spans(ids) => ("span_id", ids, false),
        };
        let mut out = WholeSpans { spans: Vec::new(), scores: Vec::new(), ids_read: 0 };
        if ids.is_empty() {
            return Ok(out);
        }
        let conn = self.reader()?;
        // One snapshot: a checkpoint between two reads can give the rows other numbers.
        let tx = conn.unchecked_transaction()?;
        let mut found: HashMap<String, Vec<SpanRef>> = HashMap::new();
        let mut stmt = tx.prepare(&format!(
            "SELECT {column}, span_id, rowid, payload_bytes
             FROM spans
             WHERE {column} IN ({})
             ORDER BY start_time_ns, span_id",
            marks(ids.len())
        ))?;
        let rows = stmt.query_map(params_from_iter(ids), |row| {
            let span = SpanRef { span_id: row.get(1)?, row: row.get(2)?, bytes: row.get(3)? };
            Ok((row.get::<_, String>(0)?, span))
        })?;
        for row in rows {
            let (id, span) = row?;
            found.entry(id).or_default().push(span);
        }
        let mut refs: Vec<SpanRef> = Vec::new();
        let mut held = 0;
        for id in ids {
            let spans = found.remove(id).unwrap_or_default();
            let bytes: i64 = spans.iter().map(|span| span.bytes).sum();
            if out.ids_read > 0 && held + bytes > max_bytes {
                break;
            }
            held += bytes;
            refs.extend(spans);
            out.ids_read += 1;
        }
        let missing = read_refs(&tx, &refs, &mut |span| {
            out.spans.push(span);
            ControlFlow::Continue(())
        })?;
        anyhow::ensure!(missing == 0, "{missing} spans moved while they were read");
        if with_scores {
            out.scores = self.list_trace_scores(&ids[..out.ids_read], "")?;
        }
        Ok(out)
    }

    /// The number of the last write to spans.
    pub fn last_change(&self) -> i64 {
        self.last_change.load(Ordering::Acquire)
    }

    /// Whether the rows of an older layout are all moved.
    pub fn is_complete(&self) -> bool {
        self.complete.load(Ordering::Acquire)
    }

    pub fn set_memory(&self, bytes: u64) -> Result<()> {
        Ok(self
            .reader()?
            .execute_batch(&trace_types::memory_sql(bytes))?)
    }

    /// Those of the newest `scan_limit` spans received since `since_received_ms` that lack a final
    /// score, or changed since theirs. The latest arrival comes first.
    pub fn score_candidates(
        &self,
        since_received_ms: i64,
        scan_limit: usize,
    ) -> Result<Vec<ScoreCandidate>> {
        let conn = self.reader()?;
        let mut stmt = conn.prepare(
            "WITH newest AS (
                 SELECT span_id, trace_id, start_time_ns, received_at_ms, payload_bytes, change_seq,
                        rowid AS stored
                 FROM spans
                 WHERE received_at_ms >= ?
                 ORDER BY start_time_ns DESC, span_id DESC
                 LIMIT ?
             ),
             open AS (
                 SELECT n.*, e.span_id IS NOT NULL AND e.has_score AS scored
                 FROM newest n LEFT JOIN span_evals e ON e.span_id = n.span_id
                 WHERE e.span_id IS NULL OR NOT e.has_score
                    OR (e.fingerprint <> '' AND e.checked_change < n.change_seq)
             ),
             sizes AS (
                 SELECT trace_id, CAST(sum(payload_bytes) AS BIGINT) AS bytes
                 FROM spans
                 WHERE trace_id IN (SELECT trace_id FROM open)
                 GROUP BY trace_id
             )
             SELECT o.span_id, o.stored, o.payload_bytes, o.trace_id,
                    o.change_seq, o.scored, COALESCE(s.bytes, 0)
             FROM open o JOIN sizes s ON s.trace_id = o.trace_id
             ORDER BY o.received_at_ms DESC, o.start_time_ns DESC",
        )?;
        let found = stmt
            .query_map(params![since_received_ms, scan_limit as i64], |row| {
                Ok(ScoreCandidate {
                    span: SpanRef {
                        span_id: row.get(0)?,
                        row: row.get(1)?,
                        bytes: row.get(2)?,
                    },
                    trace_id: row.get(3)?,
                    change_seq: row.get(4)?,
                    scored: row.get(5)?,
                    trace_bytes: row.get(6)?,
                })
            })?
            .collect::<duckdb::Result<_>>()?;
        Ok(found)
    }

    /// Those of `trace_ids` with one root whose first `span_cap` spans all have a final score.
    pub fn fully_scored_traces(
        &self,
        trace_ids: &[String],
        span_cap: usize,
    ) -> Result<Vec<String>> {
        if trace_ids.is_empty() {
            return Ok(Vec::new());
        }
        let conn = self.reader()?;
        let mut stmt = conn.prepare(&format!(
            "WITH first AS (
                 SELECT trace_id, span_id, parent_span_id IS NULL OR parent_span_id = '' AS is_root
                 FROM spans
                 WHERE trace_id IN ({})
                 QUALIFY row_number() OVER (
                     PARTITION BY trace_id ORDER BY start_time_ns, span_id
                 ) <= {span_cap}
             )
             SELECT f.trace_id
             FROM first f LEFT JOIN span_evals e ON e.span_id = f.span_id
             GROUP BY f.trace_id
             HAVING count(*) FILTER (WHERE f.is_root) = 1
                AND bool_and(COALESCE(e.has_score, FALSE))
             ORDER BY f.trace_id",
            marks(trace_ids.len())
        ))?;
        let found = stmt
            .query_map(params_from_iter(trace_ids), |row| row.get(0))?
            .collect::<duckdb::Result<_>>()?;
        Ok(found)
    }
}

impl SpanSource for Store {
    fn latest_change(&self) -> Result<Option<i64>> {
        Ok(self.is_complete().then(|| self.last_change()))
    }

    fn changed(
        &self,
        key: SpanKey,
        after: &Change,
        until: &Change,
        since_received_ms: i64,
        limit: usize,
    ) -> Result<Vec<Change>> {
        let column = column(key);
        let conn = self.reader()?;
        let mut stmt = conn.prepare(&format!(
            "SELECT {column}, max(change_seq) AS seq
             FROM spans
             WHERE change_seq >= ? AND received_at_ms >= ?
             GROUP BY {column}
             HAVING (seq > ? OR (seq = ? AND {column} > ?))
                AND (seq < ? OR (seq = ? AND {column} <= ?))
             ORDER BY seq, {column}
             LIMIT ?"
        ))?;
        let found = stmt
            .query_map(
                params![
                    after.seq,
                    since_received_ms,
                    after.seq,
                    after.seq,
                    after.key,
                    until.seq,
                    until.seq,
                    until.key,
                    limit as i64
                ],
                |row| {
                    Ok(Change {
                        key: row.get(0)?,
                        seq: row.get(1)?,
                    })
                },
            )?
            .collect::<duckdb::Result<_>>()?;
        Ok(found)
    }

    fn latest_groups(&self, since_received_ms: i64, spans: usize) -> Result<Vec<String>> {
        let conn = self.reader()?;
        let mut stmt = conn.prepare(
            "SELECT group_key FROM (
                 SELECT group_key, latest,
                        sum(spans) OVER (ORDER BY latest DESC, group_key) - spans AS before
                 FROM (
                     SELECT group_key, max(start_time_ns) AS latest, count(*) AS spans
                     FROM spans WHERE received_at_ms >= ? GROUP BY group_key
                 )
             )
             WHERE before < ?
             ORDER BY latest DESC, group_key",
        )?;
        let found = stmt
            .query_map(params![since_received_ms, spans as i64], |row| row.get(0))?
            .collect::<duckdb::Result<_>>()?;
        Ok(found)
    }

    fn for_each_span(
        &self,
        key: SpanKey,
        keys: &[String],
        since_received_ms: i64,
        visit: &mut dyn FnMut(SpanRecord) -> ControlFlow<()>,
    ) -> Result<()> {
        if keys.is_empty() {
            return Ok(());
        }
        let mut args: Vec<SqlValue> = keys.iter().cloned().map(SqlValue::Text).collect();
        args.push(SqlValue::BigInt(since_received_ms));
        // One snapshot: a checkpoint between two reads can give the rows other numbers.
        let conn = self.reader()?;
        let tx = conn.unchecked_transaction()?;
        let refs: Vec<SpanRef> = tx
            .prepare(&format!(
                "SELECT span_id, rowid, payload_bytes
                 FROM spans
                 WHERE {} IN ({}) AND received_at_ms >= ?
                 ORDER BY start_time_ns, span_id",
                column(key),
                marks(keys.len())
            ))?
            .query_map(params_from_iter(args), |row| {
                Ok(SpanRef {
                    span_id: row.get(0)?,
                    row: row.get(1)?,
                    bytes: row.get(2)?,
                })
            })?
            .collect::<duckdb::Result<_>>()?;
        let missing = read_refs(&tx, &refs, visit)?;
        anyhow::ensure!(missing == 0, "{missing} spans moved while they were read");
        Ok(())
    }
}
