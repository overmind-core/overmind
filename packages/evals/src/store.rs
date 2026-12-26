//! DuckDB persistence for live span and trajectory evaluations, sharing the
//! project's DuckDB file via `from_shared_connection` just like `SignalStore` and `GraphStore`.

use std::{
    collections::{BTreeMap, HashMap, HashSet},
    ops::Range,
    path::Path,
    sync::{Arc, Mutex},
    time::{SystemTime, UNIX_EPOCH},
};

use anyhow::{Context, Result};
use duckdb::{Appender, Connection, OptionalExt, Row, params, params_from_iter, types::Value as SqlValue};
use serde_json::Value;
use trace_types::{
    OpenFile, is_out_of_memory,
    texts::{self, TextIds, TextWriter, plain_place, restore_plain},
};

use crate::model::{CLAIM_TTL_MS, Metric, SpanEvalState, SpanMetric, TrajectoryEvalState};

/// A span as it was compared with its score.
pub struct Checked {
    pub span_id: String,
    pub fingerprint: String,
    pub change: i64,
}

const SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS span_evals (
    span_id VARCHAR PRIMARY KEY,
    trace_id VARCHAR NOT NULL,
    version INTEGER NOT NULL DEFAULT 0,
    intent VARCHAR NOT NULL DEFAULT '',
    fingerprint VARCHAR NOT NULL DEFAULT '',
    has_score BOOLEAN NOT NULL DEFAULT FALSE,
    score DOUBLE,
    metrics JSON NOT NULL,
    partial JSON NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    error VARCHAR NOT NULL DEFAULT '',
    claimed_at_ms BIGINT,
    updated_at_ms BIGINT NOT NULL
);
-- The change of the span that its fingerprint was last compared with.
ALTER TABLE span_evals ADD COLUMN IF NOT EXISTS checked_change BIGINT DEFAULT 0;
CREATE INDEX IF NOT EXISTS span_evals_trace_idx ON span_evals (trace_id);
CREATE INDEX IF NOT EXISTS span_evals_updated_idx ON span_evals (updated_at_ms);

CREATE TABLE IF NOT EXISTS trajectory_evals (
    trace_id VARCHAR PRIMARY KEY,
    root_span_id VARCHAR NOT NULL,
    span_count INTEGER NOT NULL DEFAULT 0,
    has_trajectory BOOLEAN NOT NULL DEFAULT FALSE,
    score DOUBLE,
    passed BOOLEAN,
    metrics JSON NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    updated_at_ms BIGINT NOT NULL
);
CREATE INDEX IF NOT EXISTS trajectory_evals_updated_idx ON trajectory_evals (updated_at_ms);

CREATE TABLE IF NOT EXISTS eval_scores (
    source_type VARCHAR NOT NULL,
    source_id VARCHAR NOT NULL,
    trace_id VARCHAR NOT NULL,
    score DOUBLE,
    metrics JSON NOT NULL,
    created_at_ms BIGINT NOT NULL
);
CREATE INDEX IF NOT EXISTS eval_scores_source_idx ON eval_scores (source_type, source_id);
CREATE INDEX IF NOT EXISTS eval_scores_trace_idx ON eval_scores (trace_id);
";

/// The number each check gave a span, because reading `eval_scores.metrics` unpacks every reason.
const CHECK_SCORES: &str = "CREATE TABLE check_scores (
    span_id VARCHAR NOT NULL,
    created_at_ms BIGINT NOT NULL,
    name VARCHAR NOT NULL,
    score DOUBLE NOT NULL
);";
/// DuckDB unpacks this many rows of a column together.
const BLOCK_ROWS: i64 = 2_048;

const SPAN_EVAL_SELECT: &str = "span_id, trace_id, version, intent, fingerprint, has_score, \
    score, metrics::VARCHAR, partial::VARCHAR, attempts, error";

const TRAJ_EVAL_SELECT: &str = "trace_id, root_span_id, span_count, has_trajectory, \
    score, passed, metrics::VARCHAR, attempts";

const READ_POOL_SIZE: usize = 4;

#[derive(Debug, Clone)]
pub struct EvalScoreRecord {
    pub source_type: String,
    pub source_id: String,
    pub trace_id: String,
    pub score: Option<f64>,
    pub metrics_json: String,
    pub created_at_ms: i64,
}

/// One span's evaluation as the backend kept it: `{score, metrics, intent, version, trajectory}`.
#[derive(Debug, Clone)]
pub struct PastEval {
    pub span_id: String,
    pub trace_id: String,
    pub evaluation: Value,
    pub at_ms: i64,
}

#[derive(Clone)]
pub struct EvalStore {
    writer: Arc<Mutex<Connection>>,
    readers: Arc<Mutex<Vec<Connection>>>,
    read_pool_size: usize,
    text_ids: Arc<TextIds>,
    /// Last, so that the connections close before it is let go.
    _file: Option<Arc<OpenFile>>,
}

struct Reader<'a> {
    conn: Option<Connection>,
    pool: &'a Mutex<Vec<Connection>>,
    max_size: usize,
}

impl std::ops::Deref for Reader<'_> {
    type Target = Connection;

    fn deref(&self) -> &Connection {
        self.conn
            .as_ref()
            .expect("reader holds a connection until dropped")
    }
}

impl Drop for Reader<'_> {
    fn drop(&mut self) {
        if let Some(conn) = self.conn.take() {
            let mut pool = self.pool.lock().unwrap_or_else(|p| p.into_inner());
            if pool.len() < self.max_size {
                pool.push(conn);
            }
        }
    }
}

impl EvalStore {
    pub fn open(path: impl AsRef<Path>) -> Result<Self> {
        let conn = Connection::open(path.as_ref())
            .with_context(|| format!("opening evals duckdb at {}", path.as_ref().display()))?;
        Self::from_shared_connection(conn, READ_POOL_SIZE)
    }

    pub fn open_in_memory() -> Result<Self> {
        let conn = Connection::open_in_memory().context("opening in-memory evals duckdb")?;
        Self::from_shared_connection(conn, READ_POOL_SIZE)
    }

    pub fn from_shared_connection(mut writer: Connection, read_pool_size: usize) -> Result<Self> {
        writer
            .execute_batch(texts::SCHEMA)
            .and_then(|()| writer.execute_batch(SCHEMA))
            .context("initializing evals schema")?;
        fill_check_scores(&mut writer).context("reading the checks of earlier scores")?;
        // The trace store counts up from 1.
        let text_ids = Arc::new(TextIds::down(&writer)?);
        let pool_size = read_pool_size.max(1);
        let mut readers = Vec::with_capacity(pool_size);
        for _ in 0..pool_size {
            readers.push(
                writer
                    .try_clone()
                    .context("cloning duckdb reader connection for evals")?,
            );
        }
        Ok(Self {
            writer: Arc::new(Mutex::new(writer)),
            readers: Arc::new(Mutex::new(readers)),
            read_pool_size: pool_size,
            text_ids,
            _file: None,
        })
    }

    /// Keeps `file` until the last clone of this store is gone.
    pub fn holding(mut self, file: Arc<OpenFile>) -> Self {
        self._file = Some(file);
        self
    }

    fn reader(&self) -> Result<Reader<'_>> {
        let pooled = self.readers.lock().unwrap_or_else(|p| p.into_inner()).pop();
        let conn = match pooled {
            Some(c) => c,
            None => {
                let writer = self.writer.lock().unwrap_or_else(|p| p.into_inner());
                writer.try_clone().context("cloning evals reader")?
            }
        };
        Ok(Reader {
            conn: Some(conn),
            pool: &self.readers,
            max_size: self.read_pool_size,
        })
    }

    pub fn get_span_eval(&self, span_id: &str) -> Result<Option<SpanEvalState>> {
        let reader = self.reader()?;
        let conn = reader.unchecked_transaction()?;
        let mut found = conn
            .query_row(
                &format!("SELECT {SPAN_EVAL_SELECT} FROM span_evals WHERE span_id = ?"),
                [span_id],
                read_span_eval,
            )
            .optional()?;
        restore_intents(&conn, found.iter_mut())?;
        Ok(found)
    }

    /// The states of these spans, without their intent.
    pub fn get_span_evals_for_ids(
        &self,
        span_ids: &[String],
    ) -> Result<HashMap<String, SpanEvalState>> {
        if span_ids.is_empty() {
            return Ok(HashMap::new());
        }
        let conn = self.reader()?;
        let mut out = HashMap::new();
        for chunk in span_ids.chunks(500) {
            let placeholders = vec!["?"; chunk.len()].join(", ");
            let sql = format!(
                "SELECT {} FROM span_evals WHERE span_id IN ({placeholders})",
                SPAN_EVAL_SELECT.replacen("intent", "'' AS intent", 1)
            );
            let args: Vec<SqlValue> = chunk.iter().cloned().map(SqlValue::Text).collect();
            let mut stmt = conn.prepare(&sql)?;
            let rows = stmt.query_map(params_from_iter(args.iter()), read_span_eval)?;
            for row in rows {
                let item = row?;
                out.insert(item.span_id.clone(), item);
            }
        }
        Ok(out)
    }

    /// Records which change of its span a finished score belongs to. A score of other evidence is
    /// left out, so that its span is scored again.
    pub fn note_checked(&self, checked: &[Checked]) -> Result<()> {
        if checked.is_empty() {
            return Ok(());
        }
        let rows = vec!["(?::VARCHAR, ?::VARCHAR, ?::BIGINT)"; checked.len()].join(", ");
        let args = checked.iter().flat_map(|span| {
            [
                SqlValue::Text(span.span_id.clone()),
                SqlValue::Text(span.fingerprint.clone()),
                SqlValue::BigInt(span.change),
            ]
        });
        let conn = self.writer.lock().unwrap_or_else(|p| p.into_inner());
        conn.execute(
            &format!(
                "UPDATE span_evals SET checked_change = v.change
                 FROM (VALUES {rows}) AS v(id, fingerprint, change)
                 WHERE span_evals.span_id = v.id AND has_score
                   AND span_evals.fingerprint = v.fingerprint"
            ),
            params_from_iter(args),
        )?;
        Ok(())
    }

    pub fn get_span_evals_for_trace(
        &self,
        trace_id: &str,
    ) -> Result<HashMap<String, SpanEvalState>> {
        let reader = self.reader()?;
        let conn = reader.unchecked_transaction()?;
        let mut stmt = conn.prepare(&format!(
            "SELECT {SPAN_EVAL_SELECT} FROM span_evals WHERE trace_id = ?"
        ))?;
        let mut found: Vec<SpanEvalState> =
            stmt.query_map([trace_id], read_span_eval)?.collect::<duckdb::Result<_>>()?;
        restore_intents(&conn, found.iter_mut())?;
        Ok(found.into_iter().map(|item| (item.span_id.clone(), item)).collect())
    }

    pub fn get_trajectory_eval(&self, trace_id: &str) -> Result<Option<TrajectoryEvalState>> {
        let conn = self.reader()?;
        conn.query_row(
            &format!("SELECT {TRAJ_EVAL_SELECT} FROM trajectory_evals WHERE trace_id = ?"),
            [trace_id],
            read_trajectory_eval,
        )
        .optional()
        .map_err(Into::into)
    }

    /// Stale-safe claim for a single span. Returns `Some(existing_or_empty_state)` if claimed,
    /// or `None` if already final (with the same fingerprint) or actively claimed by another pass.
    pub fn claim_span(
        &self,
        span_id: &str,
        trace_id: &str,
        fingerprint: &str,
    ) -> Result<Option<SpanEvalState>> {
        let now = now_ms();
        let stale_before = now - CLAIM_TTL_MS;
        let conn = self.writer.lock().unwrap_or_else(|p| p.into_inner());

        let existing: Option<(SpanEvalState, Option<i64>)> = conn
            .query_row(
                &format!(
                    "SELECT {SPAN_EVAL_SELECT}, claimed_at_ms FROM span_evals WHERE span_id = ?"
                ),
                [span_id],
                |row| Ok((read_span_eval(row)?, row.get(11)?)),
            )
            .optional()?;

        match existing {
            Some((mut state, claimed_at)) => {
                restore_intents(&conn, [&mut state])?;
                if state.has_score
                    && (state.fingerprint.is_empty() || state.fingerprint == fingerprint)
                {
                    return Ok(None);
                }
                if claimed_at.is_some_and(|ts| ts >= stale_before) {
                    return Ok(None);
                }
                // If attributes changed on re-ingest, reset state so it is scored fresh.
                let mut next = if state.has_score && state.fingerprint != fingerprint {
                    let mut reset = SpanEvalState::empty(span_id, trace_id);
                    reset.version = state.version;
                    reset
                } else {
                    state
                };
                conn.execute(
                    "UPDATE span_evals
                     SET trace_id = ?, has_score = ?, score = ?, metrics = ?, partial = ?,
                         attempts = ?, error = ?, claimed_at_ms = ?, updated_at_ms = ?
                     WHERE span_id = ?",
                    params![
                        trace_id,
                        next.has_score,
                        next.score,
                        serde_json::to_string(&next.metrics)?,
                        serde_json::to_string(&next.partial)?,
                        next.attempts as i32,
                        next.error,
                        now,
                        now,
                        span_id,
                    ],
                )?;
                next.trace_id = trace_id.to_string();
                Ok(Some(next))
            }
            None => {
                let state = SpanEvalState::empty(span_id, trace_id);
                conn.execute(
                    "INSERT INTO span_evals (
                         span_id, trace_id, version, intent, fingerprint, has_score, score,
                         metrics, partial, attempts, error, claimed_at_ms, updated_at_ms
                     ) VALUES (?, ?, 0, '', '', FALSE, NULL, '{}', '{}', 0, '', ?, ?)",
                    params![span_id, trace_id, now, now],
                )?;
                Ok(Some(state))
            }
        }
    }

    /// Persists the incremented attempt count before calling judges so hung/killed passes count.
    pub fn record_span_attempt(&self, span_id: &str, attempts: u32) -> Result<bool> {
        let now = now_ms();
        let conn = self.writer.lock().unwrap_or_else(|p| p.into_inner());
        let updated = conn.execute(
            "UPDATE span_evals SET attempts = ?, updated_at_ms = ?
             WHERE span_id = ? AND has_score = FALSE",
            params![attempts as i32, now, span_id],
        )?;
        Ok(updated > 0)
    }

    /// Persists a span's evaluation state and clears its claim. If final, appends a row
    /// to `eval_scores` and returns `true`.
    pub fn persist_span_eval(&self, state: &SpanEvalState) -> Result<bool> {
        let now = now_ms();
        let metrics_json = serde_json::to_string(&state.metrics)?;
        let partial_json = serde_json::to_string(&state.partial)?;
        let mut conn = self.writer.lock().unwrap_or_else(|p| p.into_inner());
        let tx = conn.transaction()?;
        let old: Option<String> = tx
            .query_row(
                "SELECT intent FROM span_evals WHERE span_id = ? AND has_score = FALSE",
                [&state.span_id],
                |row| row.get(0),
            )
            .optional()?;
        // A past score finished it meanwhile.
        let Some(old) = old else {
            return Ok(false);
        };
        if let Some(id) = plain_place(&old) {
            tx.execute("DELETE FROM texts WHERE id = ?", [id])?;
        }
        let mut texts = TextWriter::new(&tx, &self.text_ids)?;
        let intent = texts.plain_text(None, &state.intent)?;
        texts.finish()?;
        let updated = tx.execute(
            "UPDATE span_evals
             SET trace_id = ?, version = ?, intent = ?, fingerprint = ?, has_score = ?,
                 score = ?, metrics = ?, partial = ?, attempts = ?, error = ?,
                 claimed_at_ms = NULL, updated_at_ms = ?
             WHERE span_id = ? AND has_score = FALSE",
            params![
                state.trace_id,
                state.version as i32,
                intent,
                state.fingerprint,
                state.has_score,
                state.score,
                metrics_json,
                partial_json,
                state.attempts as i32,
                state.error,
                now,
                state.span_id,
            ],
        )?;
        let stored_final = updated > 0 && state.has_score;
        if stored_final {
            tx.execute(
                "INSERT INTO eval_scores (source_type, source_id, trace_id, score, metrics, created_at_ms)
                 VALUES ('span', ?, ?, ?, ?, ?)",
                params![state.span_id, state.trace_id, state.score, metrics_json, now],
            )?;
            let mut checks = check_appender(&tx)?;
            for (name, metric) in &state.metrics {
                if let Some(score) = metric.score {
                    checks.append_row(params![state.span_id, now, name, score])?;
                }
            }
            checks.flush()?;
        }
        tx.commit()?;
        Ok(stored_final)
    }

    /// Records a trajectory attempt before calling `PathJudgeEvaluator`.
    /// Returns `Some(new_attempts)` if this pass should proceed, `None` if already scored.
    pub fn record_trajectory_attempt(
        &self,
        trace_id: &str,
        root_span_id: &str,
        span_count: usize,
        max_attempts: u32,
    ) -> Result<Option<u32>> {
        let now = now_ms();
        let conn = self.writer.lock().unwrap_or_else(|p| p.into_inner());
        let existing: Option<(bool, i32)> = conn
            .query_row(
                "SELECT has_trajectory, attempts FROM trajectory_evals WHERE trace_id = ?",
                [trace_id],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )
            .optional()?;

        match existing {
            Some((true, _)) => Ok(None),
            Some((false, prev_attempts)) => {
                let prev = prev_attempts.max(0) as u32;
                let next = if prev >= max_attempts { prev } else { prev + 1 };
                conn.execute(
                    "UPDATE trajectory_evals SET attempts = ?, span_count = ?, updated_at_ms = ?
                     WHERE trace_id = ? AND has_trajectory = FALSE",
                    params![next as i32, span_count as i32, now, trace_id],
                )?;
                Ok(Some(next))
            }
            None => {
                conn.execute(
                    "INSERT INTO trajectory_evals (
                         trace_id, root_span_id, span_count, has_trajectory, score, passed,
                         metrics, attempts, updated_at_ms
                     ) VALUES (?, ?, ?, FALSE, NULL, NULL, '{}', 1, ?)",
                    params![trace_id, root_span_id, span_count as i32, now],
                )?;
                Ok(Some(1))
            }
        }
    }

    /// Persists a completed trajectory evaluation and appends a history row to `eval_scores`.
    pub fn persist_trajectory_eval(&self, state: &TrajectoryEvalState) -> Result<bool> {
        let now = now_ms();
        let metrics_json = serde_json::to_string(&state.metrics)?;
        let conn = self.writer.lock().unwrap_or_else(|p| p.into_inner());
        let updated = conn.execute(
            "UPDATE trajectory_evals
             SET root_span_id = ?, span_count = ?, has_trajectory = TRUE,
                 score = ?, passed = ?, metrics = ?, attempts = ?, updated_at_ms = ?
             WHERE trace_id = ? AND has_trajectory = FALSE",
            params![
                state.root_span_id,
                state.span_count as i32,
                state.score,
                state.passed,
                metrics_json,
                state.attempts as i32,
                now,
                state.trace_id,
            ],
        )?;
        let stored = updated > 0;
        if stored {
            conn.execute(
                "INSERT INTO eval_scores (source_type, source_id, trace_id, score, metrics, created_at_ms)
                 VALUES ('trajectory', ?, ?, ?, ?, ?)",
                params![state.trace_id, state.trace_id, state.score, metrics_json, now],
            )?;
        }
        Ok(stored)
    }

    pub fn scored_span_ids(&self) -> Result<HashSet<String>> {
        let conn = self.reader()?;
        let mut stmt = conn.prepare("SELECT span_id FROM span_evals WHERE has_score")?;
        let ids = stmt
            .query_map([], |row| row.get(0))?
            .collect::<duckdb::Result<HashSet<String>>>()?;
        Ok(ids)
    }

    /// Keeps finished scores from before this store. A score given here since then stays.
    pub fn import_past(&self, evals: &[PastEval]) -> Result<usize> {
        let mut conn = self.writer.lock().unwrap_or_else(|p| p.into_inner());
        let tx = conn.transaction()?;
        // A live scoring that never finished gives way to the past score.
        drop_unfinished(
            &tx,
            "span_evals",
            "span_id",
            "has_score",
            evals.iter().map(|e| &e.span_id),
        )?;
        drop_unfinished(
            &tx,
            "trajectory_evals",
            "trace_id",
            "has_trajectory",
            evals
                .iter()
                .filter(|e| e.evaluation.get("trajectory").is_some())
                .map(|e| &e.trace_id),
        )?;
        let mut texts = TextWriter::new(&tx, &self.text_ids)?;
        let mut spans = held(
            &tx,
            "span_evals",
            "span_id",
            evals.iter().map(|e| &e.span_id),
        )?;
        let mut traces = held(
            &tx,
            "trajectory_evals",
            "trace_id",
            evals.iter().map(|e| &e.trace_id),
        )?;
        let mut added = Vec::new();
        for past in evals {
            if past.evaluation.get("score").is_some() && spans.insert(past.span_id.clone()) {
                let trajectory = past.evaluation.get("trajectory").filter(|t| t.is_object());
                added.push((
                    past,
                    trajectory.filter(|_| traces.insert(past.trace_id.clone())),
                ));
            }
        }

        let mut rows = tx.appender_with_columns(
            "span_evals",
            &[
                "span_id",
                "trace_id",
                "version",
                "intent",
                "fingerprint",
                "has_score",
                "score",
                "metrics",
                "partial",
                "attempts",
                "error",
                "claimed_at_ms",
                "updated_at_ms",
            ],
        )?;
        for (past, _) in &added {
            let evaluation = &past.evaluation;
            rows.append_row(params![
                past.span_id,
                past.trace_id,
                evaluation
                    .get("version")
                    .and_then(Value::as_i64)
                    .unwrap_or(1) as i32,
                texts.plain_text(
                    None,
                    evaluation
                        .get("intent")
                        .and_then(Value::as_str)
                        .unwrap_or_default()
                )?,
                // The fingerprint belongs to the attributes as the backend named them. An empty
                // one keeps the score final.
                "",
                true,
                evaluation.get("score").and_then(Value::as_f64),
                object_text(evaluation.get("metrics")),
                "{}",
                1,
                "",
                None::<i64>,
                past.at_ms,
            ])?;
        }
        rows.flush()?;
        drop(rows);

        let mut rows = tx.appender_with_columns(
            "trajectory_evals",
            &[
                "trace_id",
                "root_span_id",
                "span_count",
                "has_trajectory",
                "score",
                "passed",
                "metrics",
                "attempts",
                "updated_at_ms",
            ],
        )?;
        for (past, trajectory) in &added {
            let Some(trajectory) = trajectory else {
                continue;
            };
            rows.append_row(params![
                past.trace_id,
                past.span_id,
                trajectory
                    .get("span_count")
                    .and_then(Value::as_i64)
                    .unwrap_or(0) as i32,
                true,
                trajectory.get("score").and_then(Value::as_f64),
                trajectory.get("passed").and_then(Value::as_bool),
                object_text(trajectory.get("metrics")),
                1,
                past.at_ms,
            ])?;
        }
        rows.flush()?;
        drop(rows);

        let mut history = tx.appender_with_columns(
            "eval_scores",
            &[
                "source_type",
                "source_id",
                "trace_id",
                "score",
                "metrics",
                "created_at_ms",
            ],
        )?;
        for (past, trajectory) in &added {
            let sources = [
                ("span", &past.span_id, Some(&past.evaluation)),
                ("trajectory", &past.trace_id, *trajectory),
            ];
            for (kind, id, evaluation) in sources {
                let Some(evaluation) = evaluation else {
                    continue;
                };
                history.append_row(params![
                    kind,
                    id,
                    past.trace_id,
                    evaluation.get("score").and_then(Value::as_f64),
                    object_text(evaluation.get("metrics")),
                    past.at_ms
                ])?;
            }
        }
        history.flush()?;
        drop(history);

        let mut checks = check_appender(&tx)?;
        for (past, _) in &added {
            let metrics = past.evaluation.get("metrics").and_then(Value::as_object);
            for (name, metric) in metrics.into_iter().flatten() {
                if let Some(score) = metric.get("score").and_then(Value::as_f64) {
                    checks.append_row(params![past.span_id, past.at_ms, name, score])?;
                }
            }
        }
        checks.flush()?;
        drop(checks);
        texts.finish()?;
        tx.commit()?;
        Ok(added.len())
    }

    /// Returns trace IDs that have at least one final `span_evals` row updated since
    /// `since_ms` and do not yet have a final `trajectory_evals` row.
    pub fn pending_trajectory_trace_ids(&self, since_ms: i64, limit: usize) -> Result<Vec<String>> {
        if limit == 0 {
            return Ok(Vec::new());
        }
        let conn = self.reader()?;
        let mut stmt = conn.prepare(
            "SELECT DISTINCT s.trace_id
             FROM span_evals s
             LEFT JOIN trajectory_evals t
               ON t.trace_id = s.trace_id AND t.has_trajectory = TRUE
             WHERE s.has_score = TRUE
               AND s.updated_at_ms >= ?
               AND t.trace_id IS NULL
             LIMIT ?",
        )?;
        let rows = stmt
            .query_map(params![since_ms, limit as i64], |row| {
                row.get::<_, String>(0)
            })?
            .collect::<duckdb::Result<Vec<_>>>()?;
        Ok(rows)
    }

    pub fn list_eval_scores(&self, trace_id: &str) -> Result<Vec<EvalScoreRecord>> {
        let conn = self.reader()?;
        let mut stmt = conn.prepare(
            "SELECT source_type, source_id, trace_id, score, metrics::VARCHAR, created_at_ms
             FROM eval_scores
             WHERE trace_id = ?
             ORDER BY created_at_ms ASC",
        )?;
        let rows = stmt
            .query_map([trace_id], |row| {
                Ok(EvalScoreRecord {
                    source_type: row.get(0)?,
                    source_id: row.get(1)?,
                    trace_id: row.get(2)?,
                    score: row.get(3)?,
                    metrics_json: row.get(4)?,
                    created_at_ms: row.get(5)?,
                })
            })?
            .collect::<duckdb::Result<Vec<_>>>()?;
        Ok(rows)
    }
}

/// Gives a database without `check_scores` the table, with the checks of the scores it has.
fn fill_check_scores(writer: &mut Connection) -> Result<()> {
    let exists: bool = writer.query_row(
        "SELECT count(*) > 0 FROM duckdb_tables() WHERE table_name = 'check_scores'",
        [],
        |row| row.get(0),
    )?;
    if exists {
        return Ok(());
    }
    // A failed read ends its transaction, so the reads stay out of the one that writes.
    let reader = writer.try_clone()?;
    let mut read = reader.prepare(
        "SELECT source_id, created_at_ms, m.key, try_cast(json_extract(m.value, '$.score') AS DOUBLE) AS number
         FROM (SELECT * FROM eval_scores WHERE rowid >= ? AND rowid < ? AND source_type = 'span'), json_each(metrics) m
         WHERE number IS NOT NULL",
    )?;
    let mut checks = |from: i64, until: i64| {
        read.query_map([from, until], |row| {
            Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?))
        })?
        .collect::<duckdb::Result<Vec<(String, i64, String, f64)>>>()
    };
    let rows: i64 = reader.query_row(
        "SELECT COALESCE(max(rowid) + 1, 0) FROM eval_scores",
        [],
        |row| row.get(0),
    )?;
    let tx = writer.transaction()?;
    tx.execute_batch(CHECK_SCORES)?;
    let mut table = check_appender(&tx)?;
    let mut parts: Vec<Range<i64>> = (0..rows)
        .step_by(BLOCK_ROWS as usize)
        .map(|from| from..rows.min(from + BLOCK_ROWS))
        .collect();
    while let Some(part) = parts.pop() {
        let found = match checks(part.start, part.end) {
            Err(error) if is_out_of_memory(&error) && part.end - part.start > 1 => {
                let half = part.start + (part.end - part.start) / 2;
                parts.extend([part.start..half, half..part.end]);
                continue;
            }
            found => found?,
        };
        for (span_id, created_at_ms, name, score) in found {
            table.append_row(params![span_id, created_at_ms, name, score])?;
        }
    }
    table.flush()?;
    drop(table);
    tx.commit()?;
    Ok(())
}

fn check_appender(conn: &Connection) -> duckdb::Result<Appender<'_>> {
    conn.appender_with_columns("check_scores", &["span_id", "created_at_ms", "name", "score"])
}

fn drop_unfinished<'a>(
    conn: &Connection,
    table: &str,
    column: &str,
    finished: &str,
    ids: impl Iterator<Item = &'a String>,
) -> Result<()> {
    let ids: Vec<&String> = ids.collect();
    if !ids.is_empty() {
        let marks = vec!["?"; ids.len()].join(", ");
        if table == "span_evals" {
            // Their intents go with them.
            conn.execute(
                &format!(
                    "DELETE FROM texts WHERE id IN (
                         SELECT json_extract(intent, '$.\"$text\"[0]')::BIGINT FROM span_evals
                         WHERE NOT {finished} AND {column} IN ({marks}) AND intent LIKE '{{\"$text\":%'
                     )"
                ),
                params_from_iter(&ids),
            )?;
        }
        conn.execute(
            &format!("DELETE FROM {table} WHERE NOT {finished} AND {column} IN ({marks})"),
            params_from_iter(ids),
        )?;
    }
    Ok(())
}

/// Those of `ids` that the table has.
fn held<'a>(
    conn: &Connection,
    table: &str,
    column: &str,
    ids: impl ExactSizeIterator<Item = &'a String>,
) -> Result<HashSet<String>> {
    if ids.len() == 0 {
        return Ok(HashSet::new());
    }
    let marks = vec!["?"; ids.len()].join(", ");
    let mut stmt = conn.prepare(&format!(
        "SELECT {column} FROM {table} WHERE {column} IN ({marks})"
    ))?;
    let found = stmt
        .query_map(params_from_iter(ids), |row| row.get(0))?
        .collect::<duckdb::Result<_>>()?;
    Ok(found)
}

/// Puts back the intents that were stored apart.
fn restore_intents<'s>(
    conn: &Connection,
    states: impl IntoIterator<Item = &'s mut SpanEvalState>,
) -> Result<()> {
    restore_plain(conn, states.into_iter().map(|state| &mut state.intent))
}

fn object_text(value: Option<&Value>) -> String {
    match value {
        Some(value @ Value::Object(_)) => value.to_string(),
        _ => "{}".to_string(),
    }
}

fn read_span_eval(row: &Row<'_>) -> duckdb::Result<SpanEvalState> {
    let metrics_raw: String = row.get(7)?;
    let partial_raw: String = row.get(8)?;
    let metrics: BTreeMap<String, SpanMetric> =
        serde_json::from_str(&metrics_raw).unwrap_or_default();
    let partial: BTreeMap<String, SpanMetric> =
        serde_json::from_str(&partial_raw).unwrap_or_default();
    Ok(SpanEvalState {
        span_id: row.get(0)?,
        trace_id: row.get(1)?,
        version: row.get::<_, i32>(2)?.max(0) as u32,
        intent: row.get(3)?,
        fingerprint: row.get(4)?,
        has_score: row.get(5)?,
        score: row.get(6)?,
        metrics,
        partial,
        attempts: row.get::<_, i32>(9)?.max(0) as u32,
        error: row.get(10)?,
    })
}

fn read_trajectory_eval(row: &Row<'_>) -> duckdb::Result<TrajectoryEvalState> {
    let metrics_raw: String = row.get(6)?;
    let metrics: BTreeMap<String, Metric> = serde_json::from_str(&metrics_raw).unwrap_or_default();
    Ok(TrajectoryEvalState {
        trace_id: row.get(0)?,
        root_span_id: row.get(1)?,
        span_count: row.get::<_, i32>(2)?.max(0) as usize,
        has_trajectory: row.get(3)?,
        score: row.get(4)?,
        passed: row.get(5)?,
        metrics,
        attempts: row.get::<_, i32>(7)?.max(0) as u32,
    })
}

pub(crate) fn now_ms() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis() as i64)
        .unwrap_or_default()
}

#[cfg(test)]
mod tests {
    use serde_json::json;

    use super::*;
    use crate::model::EvalRowType;

    /// A database whose queries may use `megabytes`, as a project's database is.
    fn small_store(name: &str, megabytes: u64) -> (EvalStore, std::path::PathBuf) {
        let path = std::env::temp_dir().join(format!("evals-{name}-{}.duckdb", std::process::id()));
        let _ = std::fs::remove_file(&path);
        let conn = Connection::open(&path).unwrap();
        conn.execute_batch(&trace_types::settings_sql(&path, Some(megabytes << 20)))
            .unwrap();
        (EvalStore::from_shared_connection(conn, 2).unwrap(), path)
    }

    /// Distinct words, so that compression does not hide the size.
    fn input(seed: u64, bytes: usize) -> String {
        let mut x = seed.wrapping_mul(0x9E37_79B9_7F4A_7C15) | 1;
        let mut text = String::with_capacity(bytes + 16);
        while text.len() < bytes {
            x ^= x << 13;
            x ^= x >> 7;
            x ^= x << 17;
            text.push_str(&format!("{:x} ", x % 1_000_003));
        }
        text
    }

    #[test]
    fn scores_of_long_inputs_stay_within_a_small_memory_limit() {
        let (store, path) = small_store("intents", 64);
        let past = |n: u64| PastEval {
            span_id: format!("{n:016x}"),
            trace_id: format!("{:032x}", n / 4),
            evaluation: json!({ "score": 0.9, "intent": input(n, 150 << 10), "metrics": {} }),
            at_ms: 1,
        };
        // A block of these inputs needs several times the memory, which once locked the database.
        for batch in (0..2_100).collect::<Vec<u64>>().chunks(100) {
            let evals: Vec<PastEval> = batch.iter().map(|n| past(*n)).collect();
            assert_eq!(store.import_past(&evals).unwrap(), evals.len());
        }
        let mut live = SpanEvalState::empty("live", "trace-live");
        store.claim_span("live", "trace-live", "").unwrap();
        live.intent = input(7, 3 << 20);
        live.has_score = true;
        assert!(store.persist_span_eval(&live).unwrap());

        let found = store.get_span_eval(&format!("{:016x}", 2_099)).unwrap().unwrap();
        assert_eq!(found.intent, input(2_099, 150 << 10));
        let trace = store.get_span_evals_for_trace("trace-live").unwrap();
        assert_eq!(trace["live"].intent, live.intent);
        assert_eq!(
            store.get_span_evals_for_ids(&["live".into()]).unwrap()["live"].intent,
            "",
            "a check of many spans leaves their intents out"
        );
        drop(store);
        let _ = std::fs::remove_file(path);
    }

    #[test]
    fn a_database_without_check_scores_gets_them_from_its_history_once() {
        let (store, path) = small_store("checks", 64);
        let checks = |conn: &Connection| -> Vec<(String, i64, String, f64)> {
            conn.prepare("SELECT span_id, created_at_ms, name, score FROM check_scores ORDER BY ALL")
                .unwrap()
                .query_map([], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)))
                .unwrap()
                .collect::<duckdb::Result<_>>()
                .unwrap()
        };
        // Together the reasons take more than the memory.
        let past: Vec<PastEval> = (0..2_500)
            .map(|n: u64| PastEval {
                span_id: format!("{n:016x}"),
                trace_id: "t".into(),
                evaluation: json!({ "score": 0.5, "metrics": {
                    "$.a/b": { "score": 0.25, "reason": input(n, 40 << 10) },
                    "abstained": { "score": null, "reason": "no evidence" },
                }, "trajectory": { "score": 0.1, "metrics": { "path": { "score": 0.1 } } } }),
                at_ms: 7,
            })
            .collect();
        for batch in past.chunks(100) {
            store.import_past(batch).unwrap();
        }
        store.claim_span("live", "t", "").unwrap();
        let mut live = SpanEvalState::empty("live", "t");
        live.has_score = true;
        live.metrics.insert("format".into(), Metric::abstained("e", "r").into_span_metric(EvalRowType::Llm));
        live.metrics.insert(
            "tone".into(),
            SpanMetric { score: Some(1.0), ..live.metrics["format"].clone() },
        );
        store.persist_span_eval(&live).unwrap();

        let written = checks(&store.reader().unwrap());
        assert_eq!(written.len(), 2_501);
        assert_eq!(written[0], (format!("{:016x}", 0), 7, "$.a/b".into(), 0.25));
        assert_eq!((written[2_500].2.as_str(), written[2_500].3), ("tone", 1.0));

        store.reader().unwrap().execute_batch("DROP TABLE check_scores").unwrap();
        for _ in 0..2 {
            let conn = store.reader().unwrap().try_clone().unwrap();
            let again = EvalStore::from_shared_connection(conn, 1).unwrap();
            assert_eq!(checks(&again.reader().unwrap()), written);
        }
        drop(store);
        let _ = std::fs::remove_file(path);
    }

    #[test]
    fn a_replaced_intent_takes_its_text_with_it() {
        let (store, path) = small_store("replaced", 64);
        let texts = |store: &EvalStore| -> i64 {
            let conn = store.reader().unwrap();
            conn.query_row("SELECT count(DISTINCT id) FROM texts", [], |r| r.get(0))
                .unwrap()
        };
        store.claim_span("s", "t", "").unwrap();
        let mut state = SpanEvalState::empty("s", "t");
        state.intent = input(1, 40_000);
        store.persist_span_eval(&state).unwrap();
        state.intent = input(2, 40_000);
        store.persist_span_eval(&state).unwrap();
        assert_eq!(texts(&store), 1);
        assert_eq!(store.get_span_eval("s").unwrap().unwrap().intent, state.intent);
        // An unfinished score gives way to a past one, and so does its text.
        let past = PastEval { span_id: "s".into(), trace_id: "t".into(), evaluation: json!({ "score": 1.0, "intent": "short" }), at_ms: 1 };
        assert_eq!(store.import_past(&[past]).unwrap(), 1);
        assert_eq!(texts(&store), 0);
        drop(store);
        let _ = std::fs::remove_file(path);
    }

    #[test]
    fn a_past_score_replaces_an_unfinished_one_and_never_a_final_one() {
        let store = EvalStore::open_in_memory().unwrap();
        let past = |span: &str, trace: &str, score: f64| PastEval {
            span_id: span.into(),
            trace_id: trace.into(),
            evaluation: json!({
                "score": score,
                "metrics": {},
                "trajectory": { "score": score, "span_count": 1, "metrics": {} },
            }),
            at_ms: 1,
        };
        store.claim_span("claimed", "trace-1", "").unwrap();

        let first = [past("claimed", "trace-1", 0.7), past("new", "trace-2", 0.4)];
        assert_eq!(store.import_past(&first).unwrap(), 2);
        assert_eq!(
            store.import_past(&[past("new", "trace-2", 0.9)]).unwrap(),
            0
        );

        let score = |span: &str| store.get_span_eval(span).unwrap().unwrap().score;
        assert_eq!((score("claimed"), score("new")), (Some(0.7), Some(0.4)));
        assert_eq!(store.scored_span_ids().unwrap().len(), 2);
        let trajectory = store.get_trajectory_eval("trace-1").unwrap().unwrap();
        assert_eq!(trajectory.score, Some(0.7));
    }
}
