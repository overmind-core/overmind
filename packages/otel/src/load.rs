//! Writing the telemetry store: what was received goes in as one commit.
//!
//! The row of a trace is made from all its spans, stored and new, and the row of a session from all
//! its traces. So they are always exact: a span that arrives twice counts once, and one that
//! arrives late corrects its trace.

use std::collections::{BTreeMap, BTreeSet, HashMap};

use anyhow::{Context, Result};
use duckdb::{Appender, Connection, params};
use serde::{Deserialize, Serialize};
use serde_json::{Map, Value};
use trace_types::{
    LogEntry, MetricPoint, ScoreRecord, SpanRecord, classify_span_type, group_key, span_capability,
    span_session,
};
use uuid::Uuid;

use crate::lake::{BODY_COLUMNS, Lake, SPAN_COLUMNS};

/// A list shows no more of a status message than this. The whole message is with the body.
const MESSAGE_CHARS: usize = 1_000;

/// Temporary tables of the writing connection. `new_spans` has the columns of both span tables.
/// They are made again each time: a table that is only emptied keeps its memory for long.
const STAGING: &str = "
CREATE TEMP TABLE IF NOT EXISTS no_spans AS
    SELECT s.*, b.* EXCLUDE (project, trace_id, span_id, start_ns)
    FROM (SELECT * EXCLUDE (trace_key) FROM lake.spans) s JOIN lake.bodies b USING (span_id)
    LIMIT 0;
CREATE TEMP TABLE IF NOT EXISTS no_scores AS
    SELECT * REPLACE (''::VARCHAR AS checks) FROM lake.scores LIMIT 0;
CREATE OR REPLACE TEMP TABLE new_spans AS FROM no_spans;
CREATE OR REPLACE TEMP TABLE new_scores AS FROM no_scores;
CREATE OR REPLACE TEMP TABLE replaced AS
    SELECT project, trace_id, span_id, start_ns FROM new_spans LIMIT 0;
-- The sessions of the traces that change, with the time of these traces.
CREATE OR REPLACE TEMP TABLE touched
    (project UUID, conversation VARCHAR, session_key UBIGINT, first_ns BIGINT, last_ns BIGINT);
";
/// The part of the memory that the text of spans may take when they are written again together.
const REWRITE_SHARE: u64 = 32;

/// One row for each trace, from the rows of its spans.
const TRACE_ROWS: &str = "
SELECT project, trace_id, md5_number_lower(trace_id),
    head.span_id, head.parent_span_id, head.name, head.kind, head.start_ns, head.end_ns,
    head.duration_ns, head.status_code, head.status_message, head.service_name, head.span_type,
    head.operation, head.capability_id, head.capability_name, head.conversation_id,
    head.received_at_ms, * EXCLUDE (project, trace_id, head)
FROM (
    SELECT project, trace_id,
        -- The root, else the earliest span.
        arg_min(span, {'child': parent_span_id IS NOT NULL, 'at': start_ns, 'id': span_id}) AS head,
        min(start_ns) AS first_ns,
        max(start_ns) AS last_ns,
        max(greatest(end_ns, start_ns)) AS ended_ns,
        count(*) AS spans,
        bool_or(status_code = 2) AS failed,
        arg_min(model, start_ns) FILTER (WHERE model IS NOT NULL) AS model,
        COALESCE(E'\\n' || string_agg(DISTINCT model, E'\\n' ORDER BY model) || E'\\n', '')
            AS models,
        COALESCE(E'\\n' || string_agg(DISTINCT capability_id, E'\\n' ORDER BY capability_id)
            || E'\\n', '') AS capabilities,
        list_sort(COALESCE(list(DISTINCT conversation_id)
            FILTER (WHERE conversation_id IS NOT NULL), [])) AS conversations,
        sum(total_tokens)::BIGINT AS total_tokens,
        round(sum(cost), 6) AS cost,
        sum(cache_read_tokens)::BIGINT AS cache_read_tokens,
        sum(bytes)::BIGINT AS bytes,
        max(received_at_ms) AS last_received_ms
    FROM trace_spans span
    GROUP BY project, trace_id
)";

/// One row for each session, from the rows of its traces in `session_traces`. The score of a trace
/// is its own latest one, else the latest one of its root.
const SESSION_ROWS: &str = "
SELECT project, conversation, md5_number_lower(trim(conversation)),
    min(first_ns), max(last_ns), max(ended_ns), count(*), sum(spans)::BIGINT,
    arg_min(capability, first_ns) FILTER (WHERE capability IS NOT NULL),
    COALESCE(string_agg(DISTINCT capabilities, ''), ''),
    arg_min(model, first_ns) FILTER (WHERE model IS NOT NULL),
    sum(total_tokens)::BIGINT, round(sum(cost), 6), sum(cache_read_tokens)::BIGINT, avg(score)
FROM session_traces
LEFT JOIN (
    SELECT project, trace_id, COALESCE(
        arg_max_null(score, created_at_ms) FILTER (WHERE span_id IS NULL),
        arg_max_null(score, created_at_ms) FILTER (WHERE is_root)) AS score
    FROM lake.scores
    WHERE {scores} AND (span_id IS NULL OR is_root)
        AND trace_id IN (SELECT trace_id FROM session_traces)
    GROUP BY project, trace_id
) USING (project, trace_id)
GROUP BY project, conversation";

/// What one commit writes. The rows of a project keep the order in which they arrived.
#[derive(Debug, Default)]
pub struct Batch {
    pub spans: Vec<(Uuid, SpanRecord)>,
    pub scores: Vec<(Uuid, ScoreRecord)>,
    pub logs: Vec<(Uuid, LogEntry)>,
    pub metrics: Vec<(Uuid, MetricPoint)>,
}

/// The traces, and the groups that signals look at, whose spans a commit changed.
#[derive(Debug, Default, Clone, PartialEq, Eq)]
pub struct Changed {
    /// With the latest end of the spans that changed.
    pub traces: BTreeMap<(Uuid, String), i64>,
    pub groups: BTreeSet<(Uuid, String)>,
}

impl Batch {
    /// Everything the batch could change.
    pub fn changes(&self) -> Changed {
        let mut changed = Changed::default();
        for (project, span) in &self.spans {
            let ended = changed.traces.entry((*project, span.trace_id.clone())).or_default();
            *ended = span.end_time_ns.max(span.start_time_ns).max(*ended);
            changed.groups.insert((*project, group_key(&span.attributes, &span.trace_id)));
        }
        changed
    }
}

/// Imported spans of one name and agent, and the capability that they get.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ConnectorGroup {
    pub agent_key: String,
    pub span_name: String,
    /// Empty takes the capability away.
    pub capability_id: String,
}

/// The last commit that a writer knows of. The store refuses a writer that missed one: another
/// collector has the turn, and may have stored the same rows already.
#[derive(Debug)]
pub struct Position(i64);

impl Lake {
    /// Where the store is, and the inbox rows that its last commit holds.
    pub fn position(&self) -> Result<(Position, Vec<i64>)> {
        let conn = self.reader()?;
        let mut stmt = conn.prepare("SELECT seq, unnest(ids || [NULL]) FROM loads")?;
        let rows: Vec<(i64, Option<i64>)> = stmt
            .query_map([], |row| Ok((row.get(0)?, row.get(1)?)))?
            .collect::<duckdb::Result<_>>()?;
        let (seq, _) = rows.first().context("the telemetry store has no position")?;
        Ok((Position(*seq), rows.iter().filter_map(|(_, id)| *id).collect()))
    }

    /// Writes the batch, which came from the inbox rows `ids`, in one commit.
    pub fn load(&self, at: &mut Position, batch: &Batch, ids: &[i64]) -> Result<Changed> {
        self.commit(at, ids, |conn| {
            let changed = write_spans(conn, &batch.spans)?;
            write_scores(conn, &batch.scores)?;
            rewrite_sessions(conn)?;
            append(conn, "logs", &batch.logs, append_log)?;
            append(conn, "metric_points", &batch.metrics, append_metric)?;
            Ok(changed)
        })
    }

    /// Deletes what a connector imported, and returns how many spans that were.
    pub fn forget_connector(
        &self,
        at: &mut Position,
        project: Uuid,
        credential: &str,
        id: i64,
    ) -> Result<i64> {
        self.commit(at, &[id], |conn| {
            conn.execute(
                "CREATE OR REPLACE TEMP TABLE replaced AS
                 SELECT project, trace_id, span_id, start_ns FROM lake.spans
                 WHERE project = ? AND connector_credential = ?",
                params![project, credential],
            )?;
            let deleted = count(conn, "replaced")?;
            if deleted > 0 {
                gather_traces(conn, "replaced", project_list([project]))?;
                delete_replaced(conn, project_list([project]))?;
                rewrite_traces(conn, project_list([project]))?;
                rewrite_sessions(conn)?;
            }
            Ok(deleted)
        })
    }

    /// Fails when the store cannot write files of `bytes` now. A load of nothing writes none.
    pub fn check_storage(&self, bytes: usize) -> Result<()> {
        let conn = self.writer();
        conn.execute_batch("BEGIN")?;
        let written = conn.execute_batch(&format!(
            "INSERT INTO lake.logs BY NAME
             SELECT uuid() AS project, 0 AS time_ns, 0 AS observed_time_ns, 0 AS severity_number,
                 '' AS severity_text, string_agg(uuid()::VARCHAR, '') AS body, '' AS service_name,
                 '' AS resource_attrs, '' AS scope_name, '' AS scope_version, '' AS attributes,
                 0 AS received_at_ms
             FROM range({}) numbers(n) GROUP BY n // 10000",
            bytes / 16 + 1
        ));
        conn.execute_batch("ROLLBACK")?;
        Ok(written?)
    }

    /// Gives the next spans of these groups the group's capability, as many as fit in the memory,
    /// and returns how many that were. Call it until none is left.
    pub fn relabel_connector(
        &self,
        at: &mut Position,
        project: Uuid,
        credential: &str,
        groups: &[ConnectorGroup],
    ) -> Result<(Changed, i64)> {
        let together = self.memory_bytes / REWRITE_SHARE;
        self.commit(at, &[], |conn| {
            conn.execute_batch(
                "CREATE OR REPLACE TEMP TABLE wanted
                 (span_name VARCHAR, agent VARCHAR, capability VARCHAR)",
            )?;
            // Of two groups for the same spans the later one counts. With both, some spans would
            // always be left to change.
            let groups: HashMap<_, _> = groups
                .iter()
                .map(|group| ((&group.span_name, &group.agent_key), &group.capability_id))
                .collect();
            let mut wanted = conn.appender("wanted")?;
            for ((span_name, agent), capability) in groups {
                let capability = Some(capability).filter(|id| !id.is_empty());
                wanted.append_row(params![span_name, agent, capability])?;
            }
            wanted.flush()?;
            drop(wanted);
            conn.execute(
                &format!(
                    "CREATE OR REPLACE TEMP TABLE replaced AS
                     SELECT s.project, s.trace_id, s.span_id, s.start_ns, w.capability
                     FROM lake.spans s
                     JOIN wanted w ON w.span_name = s.name
                         AND w.agent = COALESCE(s.connector_agent, '')
                     WHERE s.project = ? AND s.connector_credential = ?
                       AND s.own_capability IS DISTINCT FROM w.capability
                     QUALIFY sum(s.bytes) OVER (ORDER BY s.start_ns, s.trace_id, s.span_id)
                         - s.bytes < {together}"
                ),
                params![project, credential],
            )?;
            let relabelled = count(conn, "replaced")?;
            if relabelled > 0 {
                let projects = project_list([project]);
                let during = during(conn, "replaced", "start_ns", "start_ns")?;
                // The spans come back as new ones, with the other capability in every place.
                conn.execute_batch(&format!(
                    "INSERT INTO new_spans BY NAME
                     SELECT s.* EXCLUDE (trace_key)
                             REPLACE (r.capability AS own_capability, COALESCE(r.capability,
                             NULLIF(b.resource_attrs ->> '$.\"overmind.capability.id\"', ''))
                             AS capability_id),
                         b.* EXCLUDE (project, trace_id, span_id, start_ns)
                             REPLACE (json_merge_patch(b.attributes,
                                 json_object('overmind.capability.id', r.capability))::VARCHAR
                                 AS attributes)
                     FROM (FROM lake.spans WHERE project IN ({projects}) AND {during}) s
                     JOIN replaced r USING (project, trace_id, span_id)
                     JOIN (FROM lake.bodies WHERE project IN ({projects}) AND {during}) b
                         USING (project, trace_id, span_id);"
                ))?;
                gather_traces(conn, "replaced", projects.clone())?;
                delete_replaced(conn, projects.clone())?;
                insert_new_spans(conn)?;
                rewrite_traces(conn, projects)?;
                rewrite_sessions(conn)?;
                conn.execute_batch(&format!(
                    "UPDATE lake.scores SET capability_id = n.capability_id
                     FROM new_spans n
                     WHERE scores.project = n.project AND scores.trace_id = n.trace_id
                       AND scores.span_id = n.span_id
                       AND scores.capability_id IS DISTINCT FROM n.capability_id"
                ))?;
            }
            Ok((changed_by(conn)?, relabelled))
        })
    }

    /// Runs `write` as one commit that also notes `ids`. Of two writers at the same time the later
    /// commit fails, because both change the row of `loads`, and nothing of it stays.
    fn commit<T>(
        &self,
        at: &mut Position,
        ids: &[i64],
        write: impl FnOnce(&Connection) -> Result<T>,
    ) -> Result<T> {
        let conn = self.writer();
        // A commit that panicked has left its transaction open.
        let _ = conn.execute_batch("ROLLBACK");
        conn.execute_batch(STAGING)?;
        conn.execute_batch("BEGIN")?;
        let committed = (|| {
            let seq: i64 = conn.query_row("SELECT seq FROM lake.loads", [], |row| row.get(0))?;
            anyhow::ensure!(seq == at.0, "another collector wrote to the telemetry store");
            let written = write(&conn)?;
            let list = ids.iter().map(i64::to_string).collect::<Vec<_>>().join(", ");
            conn.execute_batch(&format!(
                "UPDATE lake.loads SET seq = seq + 1, ids = [{list}]; COMMIT"
            ))
            .context("committing telemetry")?;
            Ok(written)
        })();
        match committed {
            Ok(_) => at.0 += 1,
            // A failed commit has ended the transaction already.
            Err(_) => drop(conn.execute_batch("ROLLBACK")),
        }
        committed
    }
}

fn project_list(projects: impl IntoIterator<Item = Uuid>) -> String {
    let quoted: BTreeSet<String> =
        projects.into_iter().map(|project| format!("'{project}'::UUID")).collect();
    quoted.into_iter().collect::<Vec<_>>().join(", ")
}

fn count(conn: &Connection, table: &str) -> Result<i64> {
    Ok(conn.query_row(&format!("SELECT count(*) FROM {table}"), [], |row| row.get(0))?)
}

fn write_spans(conn: &Connection, spans: &[(Uuid, SpanRecord)]) -> Result<Changed> {
    if spans.is_empty() {
        return Ok(Changed::default());
    }
    // Of a span that is in the batch twice, the later copy counts. The next look of a connector
    // can put a span in another trace, so for its spans the trace says nothing.
    let mut latest: HashMap<(Uuid, &str, &str), &SpanRecord> = HashMap::new();
    for (project, span) in spans {
        let connector = credential(span);
        let key = (*project, connector.unwrap_or(&span.trace_id), span.span_id.as_str());
        let kept = latest.entry(key).or_insert(span);
        if connector.is_none() || !says_no_more(span, kept) {
            *kept = span;
        }
    }
    let mut rows = conn.appender("new_spans")?;
    for ((project, ..), span) in &latest {
        append_span(&mut rows, *project, span)?;
    }
    rows.flush()?;
    drop(rows);

    let projects = project_list(spans.iter().map(|(project, _)| *project));
    conn.execute_batch(
        "CREATE OR REPLACE TEMP TABLE affected AS SELECT DISTINCT project, trace_id FROM new_spans",
    )?;
    if latest.values().any(|span| credential(span).is_some()) {
        let during = during(conn, "new_spans", "start_ns", "start_ns")?;
        conn.execute_batch(&format!(
            "INSERT INTO affected
             SELECT DISTINCT project, trace_id FROM lake.spans
             WHERE project IN ({projects}) AND {during}
               AND (project, connector_credential, span_id) IN (
                   SELECT project, connector_credential, span_id FROM new_spans
                   WHERE connector_credential IS NOT NULL)
               AND (project, trace_id) NOT IN (SELECT project, trace_id FROM affected)"
        ))?;
    }
    gather_traces(conn, "affected", projects.clone())?;
    // A connector reads the same window again and again. Its copy replaces the stored one only
    // with a higher version, or when it brings the ancestry that the stored one lacks.
    conn.execute_batch(
        "CREATE OR REPLACE TEMP TABLE replaced AS
         SELECT s.project, s.trace_id, s.span_id, s.start_ns, n.trace_id AS new_trace_id,
             n.connector_credential IS NOT NULL
             AND COALESCE(n.connector_version, -1) <= COALESCE(s.connector_version, 0)
             AND NOT (s.incomplete_ancestry AND NOT n.incomplete_ancestry) AS outdated
         FROM new_spans n JOIN trace_spans s ON s.project = n.project AND s.span_id = n.span_id
             AND (s.trace_id = n.trace_id OR s.connector_credential = n.connector_credential);
         DELETE FROM new_spans USING replaced r
         WHERE r.outdated AND new_spans.project = r.project
           AND new_spans.trace_id = r.new_trace_id AND new_spans.span_id = r.span_id;
         DELETE FROM replaced WHERE outdated;",
    )?;
    let changed = changed_by(conn)?;
    if !changed.traces.is_empty() {
        delete_replaced(conn, projects.clone())?;
        insert_new_spans(conn)?;
        rewrite_traces(conn, projects)?;
    }
    Ok(changed)
}

/// The stored traces that `table` has spans of go to `known`, and their spans to `trace_spans`.
fn gather_traces(conn: &Connection, table: &str, projects: String) -> Result<()> {
    conn.execute_batch(&format!(
        "CREATE OR REPLACE TEMP TABLE known AS
         SELECT project, trace_id, start_ns, first_ns, last_ns, conversations FROM lake.traces
         WHERE project IN ({projects})
           AND trace_key IN (SELECT md5_number_lower(trace_id) FROM {table});
         -- Two projects can have the same trace, and two IDs the same key.
         DELETE FROM known
         WHERE (project, trace_id) NOT IN (SELECT project, trace_id FROM {table});"
    ))?;
    let during = during(conn, "known", "first_ns", "last_ns")?;
    conn.execute_batch(&format!(
        "CREATE OR REPLACE TEMP TABLE trace_spans AS
         SELECT {SPAN_COLUMNS} FROM lake.spans
         WHERE project IN ({projects}) AND {during}
           AND trace_key IN (SELECT md5_number_lower(trace_id) FROM known)
           AND (project, trace_id) IN (SELECT project, trace_id FROM known)"
    ))?;
    Ok(())
}

/// A condition on `start_ns` for the time that the rows of `table` cover. The bounds are written
/// out, because DuckLake chooses the files before the query runs.
fn during(conn: &Connection, table: &str, from: &str, to: &str) -> Result<String> {
    let bounds: (Option<i64>, Option<i64>) = conn.query_row(
        &format!("SELECT min({from}), max({to}) FROM {table}"),
        [],
        |row| Ok((row.get(0)?, row.get(1)?)),
    )?;
    Ok(match bounds {
        (Some(from), Some(to)) => format!("start_ns BETWEEN {from} AND {to}"),
        _ => "FALSE".into(),
    })
}

/// Removes the spans in `replaced` from the store and from `trace_spans`.
fn delete_replaced(conn: &Connection, projects: String) -> Result<()> {
    if count(conn, "replaced")? == 0 {
        return Ok(());
    }
    let during = during(conn, "replaced", "start_ns", "start_ns")?;
    let which = "(project, trace_id, span_id) IN (SELECT project, trace_id, span_id FROM replaced)";
    conn.execute_batch(&format!(
        "DELETE FROM lake.spans WHERE project IN ({projects}) AND {during} AND {which};
         DELETE FROM lake.bodies WHERE project IN ({projects}) AND {during} AND {which};
         DELETE FROM trace_spans WHERE {which};"
    ))?;
    Ok(())
}

fn insert_new_spans(conn: &Connection) -> Result<()> {
    conn.execute_batch(&format!(
        "INSERT INTO lake.spans SELECT {SPAN_COLUMNS}, md5_number_lower(trace_id) FROM new_spans;
         INSERT INTO lake.bodies SELECT {BODY_COLUMNS} FROM new_spans;
         INSERT INTO trace_spans SELECT {SPAN_COLUMNS} FROM new_spans;"
    ))?;
    Ok(())
}

/// Replaces the rows of the traces that `new_spans` or `replaced` changed.
fn rewrite_traces(conn: &Connection, projects: String) -> Result<()> {
    conn.execute_batch(
        "CREATE OR REPLACE TEMP TABLE changed AS
         SELECT project, trace_id FROM replaced UNION SELECT project, trace_id FROM new_spans;
         DELETE FROM known WHERE (project, trace_id) NOT IN (SELECT project, trace_id FROM changed);
         DELETE FROM trace_spans
         WHERE (project, trace_id) NOT IN (SELECT project, trace_id FROM changed);",
    )?;
    if count(conn, "known")? > 0 {
        let during = during(conn, "known", "start_ns", "start_ns")?;
        conn.execute_batch(&format!(
            "DELETE FROM lake.traces WHERE project IN ({projects}) AND {during}
             AND (project, trace_id) IN (SELECT project, trace_id FROM known)"
        ))?;
    }
    conn.execute_batch(&format!(
        "CREATE OR REPLACE TEMP TABLE rewritten AS SELECT * FROM lake.traces LIMIT 0;
         INSERT INTO rewritten {TRACE_ROWS};
         INSERT INTO lake.traces FROM rewritten;
         CREATE OR REPLACE TEMP TABLE gone AS
         SELECT project, trace_id FROM known
         WHERE (project, trace_id) NOT IN (SELECT project, trace_id FROM trace_spans);"
    ))?;
    if count(conn, "gone")? > 0 {
        conn.execute_batch(&format!(
            "DELETE FROM lake.scores WHERE project IN ({projects})
             AND (project, trace_id) IN (SELECT project, trace_id FROM gone)"
        ))?;
    }
    // A trace can also have left a session.
    touch_sessions(conn, "known")?;
    touch_sessions(conn, "rewritten")
}

/// Notes the sessions of the traces in `table`, whose rows have to be made again.
fn touch_sessions(conn: &Connection, table: &str) -> Result<()> {
    conn.execute_batch(&format!(
        "INSERT INTO touched
         SELECT project, conversation, md5_number_lower(trim(conversation)), first_ns, last_ns
         FROM (SELECT project, unnest(conversations) AS conversation, first_ns, last_ns FROM {table})"
    ))?;
    Ok(())
}

/// Replaces the rows of the sessions in `touched`.
fn rewrite_sessions(conn: &Connection) -> Result<()> {
    if count(conn, "touched")? == 0 {
        return Ok(());
    }
    let projects: Vec<Uuid> = conn
        .prepare("SELECT DISTINCT project FROM touched")?
        .query_map([], |row| row.get(0))?
        .collect::<duckdb::Result<_>>()?;
    let of_projects = format!("project IN ({})", project_list(projects));
    let is_touched = "(project, conversation) IN (SELECT project, conversation FROM touched)";
    let stored = format!(
        "{of_projects} AND session_key IN (SELECT session_key FROM touched) AND {is_touched}"
    );
    conn.execute_batch(&format!(
        "INSERT INTO touched SELECT project, conversation, session_key, first_ns, last_ns
         FROM lake.sessions WHERE {stored}"
    ))?;
    // The time of all traces of these sessions, those that changed and the others.
    let traces = during(conn, "touched", "first_ns", "last_ns")?;
    // A score has the start that its trace had then, and a span that is sent again can move it.
    let scores = during(conn, "touched", "first_ns - 86400000000000", "last_ns")?;
    conn.execute_batch(&format!(
        "CREATE OR REPLACE TEMP TABLE session_traces AS
         SELECT * EXCLUDE (conversations),
             COALESCE(capability_id, NULLIF(split_part(capabilities, E'\\n', 2), '')) AS capability
         FROM (
             SELECT *, unnest(conversations) AS conversation FROM lake.traces
             WHERE {of_projects} AND {traces}
         ) WHERE {is_touched};
         DELETE FROM lake.sessions WHERE {stored};
         INSERT INTO lake.sessions {};",
        SESSION_ROWS.replace("{scores}", &format!("{of_projects} AND {scores}"))
    ))?;
    Ok(())
}

fn changed_by(conn: &Connection) -> Result<Changed> {
    let traces = conn
        .prepare(
            "SELECT project, trace_id, max(greatest(end_ns, start_ns)) FROM new_spans
             GROUP BY project, trace_id",
        )?
        .query_map([], |row| Ok(((row.get(0)?, row.get(1)?), row.get(2)?)))?
        .collect::<duckdb::Result<_>>()?;
    let groups = conn
        .prepare("SELECT DISTINCT project, group_key FROM new_spans")?
        .query_map([], |row| Ok((row.get(0)?, row.get(1)?)))?
        .collect::<duckdb::Result<_>>()?;
    Ok(Changed { traces, groups })
}

fn write_scores(conn: &Connection, scores: &[(Uuid, ScoreRecord)]) -> Result<()> {
    if scores.is_empty() {
        return Ok(());
    }
    let mut rows = conn.appender("new_scores")?;
    for (project, score) in scores {
        let checks: Vec<Value> = score
            .checks()
            .map(|(name, score)| serde_json::json!({ "name": name, "score": score }))
            .collect();
        rows.append_row(params![
            project,
            score.trace_id,
            score.span_id,
            score.start_ns,
            score.is_root,
            score.capability_id,
            score.score,
            score.passed,
            Value::Array(checks).to_string(),
            score.metrics.to_string(),
            score.reason,
            score.fingerprint,
            score.span_count,
            score.created_at_ms,
        ])?;
    }
    rows.flush()?;
    drop(rows);
    conn.execute_batch(
        "INSERT INTO lake.scores
         SELECT * REPLACE (from_json(checks, '[{\"name\": \"VARCHAR\", \"score\": \"DOUBLE\"}]')
             AS checks)
         FROM new_scores",
    )?;
    // The score of a session is that of its traces.
    let projects = project_list(scores.iter().map(|(project, _)| *project));
    let of_trace = "FROM new_scores WHERE span_id IS NULL OR is_root";
    conn.execute_batch(&format!(
        "CREATE OR REPLACE TEMP TABLE scored AS
         SELECT project, conversations, first_ns, last_ns FROM lake.traces
         WHERE project IN ({projects})
           AND trace_key IN (SELECT md5_number_lower(trace_id) {of_trace})
           AND (project, trace_id) IN (SELECT project, trace_id {of_trace})"
    ))?;
    touch_sessions(conn, "scored")
}

fn append<T>(
    conn: &Connection,
    table: &str,
    rows: &[(Uuid, T)],
    row: fn(&mut Appender<'_>, Uuid, &T) -> duckdb::Result<()>,
) -> Result<()> {
    if rows.is_empty() {
        return Ok(());
    }
    conn.execute_batch(&format!(
        "CREATE OR REPLACE TEMP TABLE new_rows AS SELECT * FROM lake.{table} LIMIT 0"
    ))?;
    let mut appender = conn.appender("new_rows")?;
    for (project, item) in rows {
        row(&mut appender, *project, item)?;
    }
    appender.flush()?;
    drop(appender);
    conn.execute_batch(&format!("INSERT INTO lake.{table} FROM new_rows"))?;
    Ok(())
}

fn text<'v>(values: &'v Map<String, Value>, key: &str) -> Option<&'v str> {
    values.get(key)?.as_str().map(str::trim).filter(|text| !text.is_empty())
}

/// Whether an imported copy of a span has no higher version than another one, and no ancestry that
/// the other one lacks. `write_spans` has the same rule for the copies that are stored.
fn says_no_more(copy: &SpanRecord, other: &SpanRecord) -> bool {
    let version = |span: &SpanRecord| whole_number(span.attributes.get("connector.version"));
    let is_whole = |span: &SpanRecord| {
        span.attributes.get("connector.incomplete_ancestry") != Some(&Value::Bool(true))
    };
    version(copy).unwrap_or(-1) <= version(other).unwrap_or(0) && !(is_whole(copy) && !is_whole(other))
}

/// The connector that imported the span.
fn credential(span: &SpanRecord) -> Option<&str> {
    text(span.resource_attrs.as_object()?, "connector.credential_id")
}

fn whole_number(value: Option<&Value>) -> Option<i64> {
    match value? {
        Value::String(text) => text.trim().parse().ok(),
        other => other.as_i64(),
    }
}

fn append_span(rows: &mut Appender<'_>, project: Uuid, span: &SpanRecord) -> duckdb::Result<()> {
    let none = Map::new();
    let attributes = span.attributes.as_object().unwrap_or(&none);
    let credential = credential(span);
    let shown = span.status_message.char_indices().nth(MESSAGE_CHARS);
    let message = shown.map_or(&*span.status_message, |(end, _)| &span.status_message[..end]);
    let texts = [&span.resource_attrs, &span.attributes, &span.events, &span.links]
        .map(Value::to_string);
    let bytes = texts.iter().map(String::len).sum::<usize>() + span.status_message.len();
    let parent = span.parent_span_id.as_deref().filter(|id| !id.is_empty());
    let [resource_text, attributes_text, events, links] = &texts;
    rows.append_row(params![
        project,
        span.trace_id,
        span.span_id,
        parent,
        span.name,
        span.kind,
        span.start_time_ns,
        span.end_time_ns,
        span.duration_ns,
        span.status_code,
        message,
        span.service_name,
        classify_span_type(&span.name, attributes),
        text(attributes, "gen_ai.operation.name").unwrap_or_default(),
        text(attributes, "gen_ai.tool.name"),
        span_capability(&span.attributes, &span.resource_attrs),
        text(attributes, "overmind.capability.name").unwrap_or_default(),
        text(attributes, "overmind.capability.id"),
        span_session(&span.attributes, &span.resource_attrs),
        group_key(&span.attributes, &span.trace_id),
        span.usage.model,
        span.usage.total_tokens,
        whole_number(attributes.get("gen_ai.usage.input_tokens")),
        whole_number(attributes.get("gen_ai.usage.output_tokens")),
        span.usage.cache_read_tokens,
        span.usage.cost,
        credential,
        text(attributes, "connector.agent_key"),
        whole_number(attributes.get("connector.version")),
        attributes.get("connector.incomplete_ancestry").and_then(Value::as_bool) == Some(true),
        // A connector names the trace of its source in `<source>.trace_id`.
        credential.and_then(|_| {
            let key = attributes.keys().find(|key| key.ends_with(".trace_id"))?;
            text(attributes, key)
        }),
        bytes as i64,
        span.received_at_ms,
        shown.map(|_| &span.status_message),
        span.scope_name,
        span.scope_version,
        resource_text,
        attributes_text,
        events,
        links,
    ])
}

fn append_log(rows: &mut Appender<'_>, project: Uuid, log: &LogEntry) -> duckdb::Result<()> {
    rows.append_row(params![
        project,
        log.time_ns,
        log.observed_time_ns,
        log.trace_id,
        log.span_id,
        log.severity_number,
        log.severity_text,
        log.body.to_string(),
        log.service_name,
        log.resource_attrs.to_string(),
        log.scope_name,
        log.scope_version,
        log.attributes.to_string(),
        log.received_at_ms,
    ])
}

fn append_metric(rows: &mut Appender<'_>, project: Uuid, point: &MetricPoint) -> duckdb::Result<()> {
    rows.append_row(params![
        project,
        point.metric_name,
        point.description,
        point.unit,
        point.metric_type,
        point.temporality,
        point.is_monotonic,
        point.service_name,
        point.resource_attrs.to_string(),
        point.scope_name,
        point.scope_version,
        point.attributes.to_string(),
        point.start_time_ns,
        point.time_ns,
        point.int_value,
        point.double_value,
        point.count,
        point.sum,
        point.min,
        point.max,
        point.buckets.as_ref().map(Value::to_string),
        point.received_at_ms,
        point.trace_id,
        point.span_id,
    ])
}
