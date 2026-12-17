//! Reads spans for the background workers: what changed, and the spans themselves a few at a time.

use std::{collections::HashMap, ops::ControlFlow, sync::atomic::Ordering};

use anyhow::Result;
use duckdb::{Connection, params, params_from_iter, types::Value as SqlValue};
use serde_json::Value;
use trace_types::{
    Change, ScoreCandidate, SpanKey, SpanRecord, SpanRef, SpanSource, group_key, span_capability,
    span_labels, span_session,
};

use crate::store::{SPAN_COLUMNS, SPAN_SELECT, Store, read_span};

const BATCH_SPANS: usize = 512;
/// JSON text per batch. A parsed span takes several times its text, and one span can be as large
/// as a whole export, which then travels alone.
const BATCH_BYTES: i64 = 4 * 1024 * 1024;

/// DuckDB reads every row between the first and the last one that a query asks for, in vectors of
/// this size.
const ROWS_READ_TOGETHER: i64 = 2_048;

/// Rows that get their columns between two checkpoints, and in one read. Their size is not known
/// before they are read.
const FILL_SPANS: usize = 4_096;
const FILL_CHUNK: usize = 256;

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

fn fill_rows(tx: &duckdb::Transaction<'_>, rows: &[i64]) -> Result<()> {
    let mut stmt = tx.prepare(&format!(
        "SELECT rowid, trace_id, attributes::VARCHAR, resource_attrs::VARCHAR,
                strlen(events::VARCHAR) + strlen(links::VARCHAR)
         FROM spans WHERE rowid IN ({})",
        marks(rows.len())
    ))?;
    let mut args: Vec<SqlValue> = Vec::with_capacity(rows.len() * 6);
    let mut found = stmt.query(params_from_iter(rows))?;
    while let Some(row) = found.next()? {
        let trace_id: String = row.get(1)?;
        let texts: [String; 2] = [row.get(2)?, row.get(3)?];
        let bytes = row.get::<_, i64>(4)? + texts.iter().map(|t| t.len() as i64).sum::<i64>();
        let [attributes, resource] =
            texts.map(|text| serde_json::from_str::<Value>(&text).unwrap_or_default());
        let text = |value: Option<String>| value.map_or(SqlValue::Null, SqlValue::Text);
        args.extend([
            SqlValue::BigInt(row.get(0)?),
            SqlValue::Text(group_key(&attributes, &trace_id)),
            text(span_capability(&attributes, &resource)),
            text(span_session(&attributes, &resource)),
            SqlValue::Text(span_labels(&attributes).to_string()),
            SqlValue::BigInt(bytes),
        ]);
    }
    let values =
        vec!["(?::BIGINT, ?::VARCHAR, ?::VARCHAR, ?::VARCHAR, ?::JSON, ?::BIGINT)"; args.len() / 6];
    tx.execute(
        &format!(
            "UPDATE spans
             SET group_key = v.grp, capability_id = v.capability, conversation_id = v.conversation,
                 labels = v.labels, payload_bytes = v.bytes,
                 -- Workers then read the old spans in the order in which they are stored.
                 change_seq = greatest(change_seq, v.id + 1)
             FROM (VALUES {}) AS v(id, grp, capability, conversation, labels, bytes)
             WHERE spans.rowid = v.id",
            values.join(", ")
        ),
        params_from_iter(args),
    )?;
    Ok(())
}

fn marks(count: usize) -> String {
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
        read_refs(&*self.reader()?, refs, visit)?;
        Ok(())
    }

    /// The number of the last write to spans.
    pub fn last_change(&self) -> i64 {
        self.last_change.load(Ordering::Acquire)
    }

    /// Whether `fill_columns` is through.
    pub fn is_filled(&self) -> bool {
        self.filled.load(Ordering::Acquire)
    }

    pub fn set_memory(&self, bytes: u64) -> Result<()> {
        Ok(self
            .reader()?
            .execute_batch(&trace_types::memory_sql(bytes))?)
    }

    /// Gives the next spans of a database from before the columns of `SpanColumns` those columns.
    /// Returns whether more are left. Ingest goes on between two calls.
    pub fn fill_columns(&self) -> Result<bool> {
        if self.is_filled() {
            return Ok(false);
        }
        let mut conn = self.writer();
        if !conn.is_autocommit() {
            conn.execute_batch("ROLLBACK;")?;
        }
        let rows: Vec<i64> = conn
            .prepare(&format!(
                "SELECT rowid FROM spans WHERE payload_bytes IS NULL LIMIT {FILL_SPANS}"
            ))?
            .query_map([], |row| row.get(0))?
            .collect::<duckdb::Result<_>>()?;
        if rows.is_empty() {
            self.filled.store(true, Ordering::Release);
            return Ok(false);
        }
        for chunk in rows.chunks(FILL_CHUNK) {
            let tx = conn.transaction()?;
            fill_rows(&tx, chunk)?;
            tx.commit()?;
        }
        let last = rows.iter().max().map_or(0, |row| row + 1);
        self.last_change.fetch_max(last, Ordering::AcqRel);
        // DuckDB holds updates in memory until a checkpoint, which a running read can prevent.
        if let Err(error) = conn.execute_batch("CHECKPOINT;") {
            tracing::debug!(?error, "filled spans wait for a later checkpoint");
        }
        Ok(true)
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
             SELECT o.span_id, o.stored, COALESCE(o.payload_bytes, 0), o.trace_id,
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
        Ok(self.is_filled().then(|| self.last_change()))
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
                "SELECT span_id, rowid, COALESCE(payload_bytes, 0)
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
