use std::{
    collections::{BTreeMap, BTreeSet, HashMap, HashSet},
    path::Path,
    sync::{Arc, Mutex},
    time::{SystemTime, UNIX_EPOCH},
};

use anyhow::{Context, Result};
use duckdb::{Connection, OptionalExt, params, params_from_iter};
use trace_types::{Change, OpenFile};

use crate::{
    extract::{ExtractedTrace, round_usd},
    model::{
        CodebaseContext, EdgeKind, EvalKind, ExecutionGraph, GraphEdge,
        GraphNode, GraphPath, NodeCodeContext, NodeKind, PathCodeContext, PathDetail,
        PathEvalSummary, PathLlmCallSummary, PathToolCallSummary, PathTraceEvalSummary,
        PathTraceRef,
    },
};

const SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS graph_meta (
    id INTEGER PRIMARY KEY,
    revision BIGINT NOT NULL,
    last_amended_at_ns BIGINT NOT NULL
);

CREATE TABLE IF NOT EXISTS graph_traces (
    trace_id VARCHAR PRIMARY KEY,
    service_name VARCHAR NOT NULL,
    span_count BIGINT NOT NULL,
    path_id VARCHAR NOT NULL,
    fingerprint VARCHAR NOT NULL,
    extracted_json JSON NOT NULL,
    start_time_ns BIGINT NOT NULL,
    amended_at_ns BIGINT NOT NULL
);
CREATE INDEX IF NOT EXISTS graph_traces_service_idx ON graph_traces (service_name);
CREATE INDEX IF NOT EXISTS graph_traces_path_idx ON graph_traces (path_id);
CREATE INDEX IF NOT EXISTS graph_traces_start_idx ON graph_traces (start_time_ns);

CREATE TABLE IF NOT EXISTS graph_nodes (
    node_id VARCHAR PRIMARY KEY,
    node_json JSON NOT NULL,
    trace_count BIGINT NOT NULL,
    span_count BIGINT NOT NULL
);

CREATE TABLE IF NOT EXISTS graph_edges (
    edge_id VARCHAR PRIMARY KEY,
    edge_json JSON NOT NULL,
    transition_count BIGINT NOT NULL,
    trace_count BIGINT NOT NULL
);

CREATE TABLE IF NOT EXISTS graph_paths (
    path_id VARCHAR PRIMARY KEY,
    path_json JSON NOT NULL,
    trace_count BIGINT NOT NULL,
    last_seen_ns BIGINT NOT NULL
);

CREATE TABLE IF NOT EXISTS graph_context (
    id INTEGER PRIMARY KEY,
    context_json JSON NOT NULL
);

-- The latest change that every trace up to it was read for.
CREATE TABLE IF NOT EXISTS graph_progress (
    seq BIGINT NOT NULL,
    trace_id VARCHAR NOT NULL
);
";

const READ_POOL_SIZE: usize = 4;
const TRACES_PER_READ: usize = 256;

#[derive(Clone)]
pub struct GraphStore {
    writer: Arc<Mutex<Connection>>,
    readers: Arc<Mutex<Vec<Connection>>>,
    read_pool_size: usize,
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
            let mut pool = lock(self.pool);
            if pool.len() < self.max_size {
                pool.push(conn);
            }
        }
    }
}

fn lock<T>(mutex: &Mutex<T>) -> std::sync::MutexGuard<'_, T> {
    mutex
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner())
}

impl GraphStore {
    pub fn open(path: impl AsRef<Path>) -> Result<Self> {
        Self::init_schema(Connection::open(path)?, READ_POOL_SIZE)
    }

    pub fn in_memory() -> Result<Self> {
        Self::init_schema(Connection::open_in_memory()?, READ_POOL_SIZE)
    }

    /// Keeps `file` until the last clone of this store is gone.
    pub fn holding(mut self, file: Arc<OpenFile>) -> Self {
        self._file = Some(file);
        self
    }

    /// Initializes a `GraphStore` on a sibling connection to an already-open
    /// per-project DuckDB database (sharing one `.duckdb` file with `otel` and `signals`).
    pub fn from_shared_connection(conn: Connection, read_pool_size: usize) -> Result<Self> {
        Self::init_schema(conn, read_pool_size.clamp(1, 16))
    }

    fn init_schema(conn: Connection, read_pool_size: usize) -> Result<Self> {
        conn.execute_batch(SCHEMA)
            .context("creating execution graph schema")?;
        conn.execute(
            "INSERT INTO graph_meta (id, revision, last_amended_at_ns)
             VALUES (1, 0, 0)
             ON CONFLICT (id) DO NOTHING",
            [],
        )
        .context("initializing graph_meta row")?;

        let readers = (0..read_pool_size)
            .map(|_| conn.try_clone())
            .collect::<duckdb::Result<Vec<_>>>()?;

        Ok(Self {
            writer: Arc::new(Mutex::new(conn)),
            readers: Arc::new(Mutex::new(readers)),
            read_pool_size,
            _file: None,
        })
    }

    fn reader(&self) -> Result<Reader<'_>> {
        let pooled = lock(&self.readers).pop();
        let conn = match pooled {
            Some(conn) => conn,
            None => lock(&self.writer).try_clone()?,
        };
        Ok(Reader {
            conn: Some(conn),
            pool: &self.readers,
            max_size: self.read_pool_size,
        })
    }

    pub fn revision(&self) -> Result<u64> {
        let conn = self.reader()?;
        let (rev, _) = read_meta(&conn)?;
        Ok(rev)
    }

    pub fn progress(&self) -> Result<Change> {
        let conn = self.reader()?;
        let progress = conn
            .query_row("SELECT seq, trace_id FROM graph_progress", [], |row| {
                Ok(Change {
                    seq: row.get(0)?,
                    key: row.get(1)?,
                })
            })
            .optional()?;
        Ok(progress.unwrap_or_default())
    }

    /// Replaces what each of these traces adds to the graph. Returns how many were not stored this
    /// way before. The totals follow with `refresh`.
    pub fn store_traces(&self, traces: &[ExtractedTrace], read_to: &Change) -> Result<usize> {
        let conn = lock(&self.writer);
        with_transaction(&conn, || {
            let mut stored = 0;
            for trace in traces {
                let known: Option<String> = conn
                    .query_row(
                        "SELECT fingerprint FROM graph_traces WHERE trace_id = ?",
                        params![trace.trace_id],
                        |row| row.get(0),
                    )
                    .optional()?;
                if known.as_ref() != Some(&trace.fingerprint) {
                    upsert_trace_row(&conn, trace, &serde_json::to_string(trace)?, now_ns())?;
                    stored += 1;
                }
            }
            if stored > 0 {
                let (revision, _) = read_meta(&conn)?;
                update_meta(&conn, revision + 1, now_ns())?;
            }
            conn.execute("DELETE FROM graph_progress", [])?;
            conn.execute(
                "INSERT INTO graph_progress VALUES (?, ?)",
                params![read_to.seq, read_to.key],
            )?;
            Ok(stored)
        })
    }

    /// Brings the nodes, edges and paths up to the stored traces, also after a stop in between.
    pub fn refresh(&self) -> Result<(usize, usize, usize, u64)> {
        let conn = lock(&self.writer);
        let (revision, amended_at_ns) = read_meta(&conn)?;
        let shown = load_materialized_context(&conn)?.map_or(0, |context| context.revision);
        if shown != revision {
            with_transaction(&conn, || {
                rebuild_materialized(&conn, revision, amended_at_ns)
            })?;
        }
        let (nodes, edges, paths) = read_materialized_counts(&conn)?;
        Ok((nodes, edges, paths, revision))
    }

    pub fn get_graph(
        &self,
        service_name: Option<&str>,
        limit_paths: usize,
    ) -> Result<ExecutionGraph> {
        let conn = self.reader()?;
        let (revision, last_amended_at_ns) = read_meta(&conn)?;

        if let Some(service) = service_name.map(str::trim).filter(|s| !s.is_empty()) {
            let mut graph = aggregate(&conn, Traces::Service(service), revision, last_amended_at_ns)?;
            if limit_paths > 0 && graph.paths.len() > limit_paths {
                graph.paths.truncate(limit_paths);
            }
            return Ok(graph);
        }

        let nodes = load_materialized_nodes(&conn)?;
        let edges = load_materialized_edges(&conn)?;
        let mut paths = load_materialized_paths(&conn)?;
        let context = load_materialized_context(&conn)?
            .unwrap_or_else(|| CodebaseContext {
                revision,
                last_amended_at_ns,
                ..Default::default()
            });

        if limit_paths > 0 && paths.len() > limit_paths {
            paths.truncate(limit_paths);
        }

        Ok(ExecutionGraph {
            nodes,
            edges,
            paths,
            context,
        })
    }

    pub fn list_paths(
        &self,
        service_name: Option<&str>,
        node_id: Option<&str>,
        limit: usize,
    ) -> Result<Vec<GraphPath>> {
        let conn = self.reader()?;
        let node_filter = node_id.map(str::trim).filter(|s| !s.is_empty());

        let mut paths = if let Some(service) = service_name.map(str::trim).filter(|s| !s.is_empty())
        {
            let (revision, last_amended_at_ns) = read_meta(&conn)?;
            aggregate(&conn, Traces::Service(service), revision, last_amended_at_ns)?.paths
        } else {
            load_materialized_paths(&conn)?
        };

        if let Some(nid) = node_filter {
            paths.retain(|p| p.node_ids.iter().any(|id| id == nid));
        }

        if limit > 0 && paths.len() > limit {
            paths.truncate(limit);
        }

        Ok(paths)
    }

    pub fn get_path_detail(&self, path_id: &str, trace_limit: usize) -> Result<Option<PathDetail>> {
        let conn = self.reader()?;
        let total_traces: i64 =
            conn.query_row("SELECT count(*) FROM graph_traces", [], |row| row.get(0))?;
        let limit = if trace_limit == 0 {
            usize::MAX
        } else {
            trace_limit
        };
        let mut path: Option<PathAgg> = None;
        let mut llm_calls = BTreeMap::new();
        let mut tool_calls = BTreeMap::new();
        let mut evals = BTreeMap::new();
        let mut code_context = CodeContextAgg::default();
        let mut traces = Vec::new();
        for_each_trace(&conn, Traces::Path(path_id), |trace| {
            add_llm_calls(&mut llm_calls, &trace);
            add_tool_calls(&mut tool_calls, &trace);
            add_evals(&mut evals, &trace);
            code_context.add(&trace);
            if traces.len() < limit {
                traces.push(trace_ref(&trace));
            }
            match &mut path {
                Some(path) => path.add(&trace),
                None => path = Some(PathAgg::new(trace)),
            }
        })?;
        let Some(path) = path.map(PathAgg::finish) else {
            return Ok(None);
        };
        Ok(Some(PathDetail {
            share_of_traces: if total_traces > 0 {
                path.trace_count as f64 / total_traces as f64
            } else {
                0.0
            },
            path,
            llm_calls: llm_call_summaries(llm_calls),
            tool_calls: tool_call_summaries(tool_calls),
            evals: eval_summaries(evals),
            code_context: code_context.finish(),
            traces,
        }))
    }
}

fn trace_ref(trace: &ExtractedTrace) -> PathTraceRef {
    PathTraceRef {
        trace_id: trace.trace_id.clone(),
        service_name: trace.service_name.clone(),
        root_span_name: trace.root_span_name.clone(),
        start_time_ns: trace.start_time_ns,
        duration_ms: trace.duration_ms,
        status_code: trace.status_code,
        span_count: trace.span_count,
        llm_calls: trace.llm_calls.len() as u64,
        tool_calls: trace.tool_calls.len() as u64,
        total_tokens: trace.total_tokens,
        cost_usd: trace.total_cost_usd,
        eval_summary: build_trace_eval_summary(trace),
        output_label: trace.output_label.clone(),
    }
}

fn with_transaction<T>(conn: &Connection, f: impl FnOnce() -> Result<T>) -> Result<T> {
    conn.execute_batch("BEGIN TRANSACTION")
        .context("starting graph transaction")?;
    match f() {
        Ok(val) => {
            conn.execute_batch("COMMIT")
                .context("committing graph transaction")?;
            Ok(val)
        }
        Err(err) => {
            let _ = conn.execute_batch("ROLLBACK");
            Err(err)
        }
    }
}

fn upsert_trace_row(
    conn: &Connection,
    extracted: &ExtractedTrace,
    extracted_json: &str,
    amended_at_ns: i64,
) -> Result<()> {
    conn.execute(
        "INSERT INTO graph_traces (
            trace_id, service_name, span_count, path_id, fingerprint,
            extracted_json, start_time_ns, amended_at_ns
         ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
         ON CONFLICT (trace_id) DO UPDATE SET
            service_name = EXCLUDED.service_name,
            span_count = EXCLUDED.span_count,
            path_id = EXCLUDED.path_id,
            fingerprint = EXCLUDED.fingerprint,
            extracted_json = EXCLUDED.extracted_json,
            start_time_ns = EXCLUDED.start_time_ns,
            amended_at_ns = EXCLUDED.amended_at_ns",
        params![
            extracted.trace_id,
            extracted.service_name,
            extracted.span_count as i64,
            extracted.path_id,
            extracted.fingerprint,
            extracted_json,
            extracted.start_time_ns,
            amended_at_ns,
        ],
    )?;
    Ok(())
}

fn update_meta(conn: &Connection, revision: u64, last_amended_at_ns: i64) -> Result<()> {
    conn.execute(
        "UPDATE graph_meta SET revision = ?, last_amended_at_ns = ? WHERE id = 1",
        params![revision as i64, last_amended_at_ns],
    )?;
    Ok(())
}

fn read_meta(conn: &Connection) -> Result<(u64, i64)> {
    let row: Option<(i64, i64)> = conn
        .query_row(
            "SELECT revision, last_amended_at_ns FROM graph_meta WHERE id = 1",
            [],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )
        .optional()?;
    Ok(row.map(|(r, ts)| (r.max(0) as u64, ts)).unwrap_or((0, 0)))
}

#[derive(Clone, Copy)]
enum Traces<'a> {
    All,
    Service(&'a str),
    /// The latest trace comes first.
    Path(&'a str),
}

/// Reads the stored traces one at a time: a long history does not fit in memory together.
fn for_each_trace(
    conn: &Connection,
    which: Traces<'_>,
    mut visit: impl FnMut(ExtractedTrace),
) -> Result<()> {
    let (filter, argument, order) = match which {
        Traces::All => ("? = ''", "", "ASC"),
        Traces::Service(name) => ("service_name = ?", name, "ASC"),
        Traces::Path(id) => ("path_id = ?", id, "DESC"),
    };
    let ids: Vec<String> = conn
        .prepare(&format!(
            "SELECT trace_id FROM graph_traces WHERE {filter}
             ORDER BY start_time_ns {order}, trace_id ASC"
        ))?
        .query_map([argument], |row| row.get(0))?
        .collect::<duckdb::Result<_>>()?;
    for batch in ids.chunks(TRACES_PER_READ) {
        let marks = vec!["?"; batch.len()].join(", ");
        let mut stmt = conn.prepare(&format!(
            "SELECT extracted_json::VARCHAR FROM graph_traces WHERE trace_id IN ({marks})
             ORDER BY start_time_ns {order}, trace_id ASC"
        ))?;
        let mut rows = stmt.query(params_from_iter(batch))?;
        while let Some(row) = rows.next()? {
            let text: String = row.get(0)?;
            visit(serde_json::from_str(&text)?);
        }
    }
    Ok(())
}

fn aggregate(
    conn: &Connection,
    which: Traces<'_>,
    revision: u64,
    last_amended_at_ns: i64,
) -> Result<ExecutionGraph> {
    let mut graph = GraphAgg::default();
    for_each_trace(conn, which, |trace| graph.add(trace))?;
    Ok(graph.finish(revision, last_amended_at_ns))
}

fn rebuild_materialized(
    conn: &Connection,
    revision: u64,
    last_amended_at_ns: i64,
) -> Result<()> {
    let graph = aggregate(conn, Traces::All, revision, last_amended_at_ns)?;

    conn.execute("DELETE FROM graph_nodes", [])?;
    for node in &graph.nodes {
        let json = serde_json::to_string(node)?;
        conn.execute(
            "INSERT INTO graph_nodes (node_id, node_json, trace_count, span_count)
             VALUES (?, ?, ?, ?)",
            params![
                node.node_id,
                json,
                node.trace_count as i64,
                node.span_count as i64
            ],
        )?;
    }

    conn.execute("DELETE FROM graph_edges", [])?;
    for edge in &graph.edges {
        let json = serde_json::to_string(edge)?;
        conn.execute(
            "INSERT INTO graph_edges (edge_id, edge_json, transition_count, trace_count)
             VALUES (?, ?, ?, ?)",
            params![
                edge.edge_id,
                json,
                edge.transition_count as i64,
                edge.trace_count as i64
            ],
        )?;
    }

    conn.execute("DELETE FROM graph_paths", [])?;
    for path in &graph.paths {
        let json = serde_json::to_string(path)?;
        conn.execute(
            "INSERT INTO graph_paths (path_id, path_json, trace_count, last_seen_ns)
             VALUES (?, ?, ?, ?)",
            params![
                path.path_id,
                json,
                path.trace_count as i64,
                path.last_seen_ns
            ],
        )?;
    }

    let ctx_json = serde_json::to_string(&graph.context)?;
    conn.execute(
        "INSERT INTO graph_context (id, context_json)
         VALUES (1, ?)
         ON CONFLICT (id) DO UPDATE SET context_json = EXCLUDED.context_json",
        params![ctx_json],
    )?;
    Ok(())
}

fn read_materialized_counts(conn: &Connection) -> Result<(usize, usize, usize)> {
    let nodes: i64 = conn.query_row("SELECT count(*) FROM graph_nodes", [], |r| r.get(0))?;
    let edges: i64 = conn.query_row("SELECT count(*) FROM graph_edges", [], |r| r.get(0))?;
    let paths: i64 = conn.query_row("SELECT count(*) FROM graph_paths", [], |r| r.get(0))?;
    Ok((
        nodes.max(0) as usize,
        edges.max(0) as usize,
        paths.max(0) as usize,
    ))
}

fn load_materialized_nodes(conn: &Connection) -> Result<Vec<GraphNode>> {
    let mut stmt = conn.prepare(
        "SELECT node_json::VARCHAR FROM graph_nodes
         ORDER BY trace_count DESC, span_count DESC, node_id ASC",
    )?;
    let items = stmt
        .query_map([], |row| {
            let text: String = row.get(0)?;
            serde_json::from_str::<GraphNode>(&text).map_err(|err| {
                duckdb::Error::FromSqlConversionFailure(
                    0,
                    duckdb::types::Type::Text,
                    Box::new(err),
                )
            })
        })?
        .collect::<duckdb::Result<Vec<_>>>()?;
    Ok(items)
}

fn load_materialized_edges(conn: &Connection) -> Result<Vec<GraphEdge>> {
    let mut stmt = conn.prepare(
        "SELECT edge_json::VARCHAR FROM graph_edges
         ORDER BY transition_count DESC, trace_count DESC, edge_id ASC",
    )?;
    let items = stmt
        .query_map([], |row| {
            let text: String = row.get(0)?;
            serde_json::from_str::<GraphEdge>(&text).map_err(|err| {
                duckdb::Error::FromSqlConversionFailure(
                    0,
                    duckdb::types::Type::Text,
                    Box::new(err),
                )
            })
        })?
        .collect::<duckdb::Result<Vec<_>>>()?;
    Ok(items)
}

fn load_materialized_paths(conn: &Connection) -> Result<Vec<GraphPath>> {
    let mut stmt = conn.prepare(
        "SELECT path_json::VARCHAR FROM graph_paths
         ORDER BY trace_count DESC, last_seen_ns DESC, path_id ASC",
    )?;
    let items = stmt
        .query_map([], |row| {
            let text: String = row.get(0)?;
            serde_json::from_str::<GraphPath>(&text).map_err(|err| {
                duckdb::Error::FromSqlConversionFailure(
                    0,
                    duckdb::types::Type::Text,
                    Box::new(err),
                )
            })
        })?
        .collect::<duckdb::Result<Vec<_>>>()?;
    Ok(items)
}

fn load_materialized_context(conn: &Connection) -> Result<Option<CodebaseContext>> {
    let text: Option<String> = conn
        .query_row(
            "SELECT context_json::VARCHAR FROM graph_context WHERE id = 1",
            [],
            |row| row.get(0),
        )
        .optional()?;
    match text {
        Some(raw) => Ok(Some(serde_json::from_str(&raw)?)),
        None => Ok(None),
    }
}

#[derive(Default)]
struct GlobalNodeAgg {
    label: String,
    kind: Option<NodeKind>,
    services: BTreeSet<String>,
    span_count: u64,
    trace_count: u64,
    error_count: u64,
    total_duration_ms: f64,
    total_tokens: u64,
    total_cost_usd: f64,
    is_entry: bool,
    is_exit: bool,
    has_self_loop: bool,
    filepaths: BTreeSet<String>,
    functions: BTreeSet<String>,
    namespaces: BTreeSet<String>,
    capabilities: BTreeSet<String>,
    models: BTreeSet<String>,
    tools: BTreeSet<String>,
    span_types: BTreeSet<String>,
}

#[derive(Default)]
struct GlobalEdgeAgg {
    from_node_id: String,
    to_node_id: String,
    kind: Option<EdgeKind>,
    transition_count: u64,
    trace_count: u64,
    is_loop: bool,
    total_gap_ms: f64,
}

#[derive(Default)]
struct GraphAgg {
    nodes: BTreeMap<String, GlobalNodeAgg>,
    edges: BTreeMap<String, GlobalEdgeAgg>,
    paths: HashMap<String, PathAgg>,
    services: BTreeSet<String>,
    traces: u64,
    spans: u64,
}

impl GraphAgg {
    fn add(&mut self, trace: ExtractedTrace) {
        self.traces += 1;
        self.spans += trace.span_count;
        self.services.extend(trace.services.iter().cloned());
        for obs in &trace.nodes {
            let agg = self.nodes.entry(obs.node_id.clone()).or_default();
            if agg.label.is_empty() {
                agg.label = obs.label.clone();
                agg.kind = Some(obs.kind);
            }
            agg.services.extend(obs.services.iter().cloned());
            agg.span_count += obs.span_count;
            agg.trace_count += 1;
            agg.error_count += obs.error_count;
            agg.total_duration_ms += obs.total_duration_ms;
            agg.total_tokens += obs.total_tokens;
            agg.total_cost_usd += obs.total_cost_usd;
            agg.is_entry |= obs.is_entry;
            agg.is_exit |= obs.is_exit;
            agg.has_self_loop |= obs.has_self_loop;
            agg.filepaths
                .extend(obs.code_context.filepaths.iter().cloned());
            agg.functions
                .extend(obs.code_context.functions.iter().cloned());
            agg.namespaces
                .extend(obs.code_context.namespaces.iter().cloned());
            agg.capabilities
                .extend(obs.code_context.capabilities.iter().cloned());
            agg.models.extend(obs.code_context.models.iter().cloned());
            agg.tools.extend(obs.code_context.tools.iter().cloned());
            agg.span_types
                .extend(obs.code_context.span_types.iter().cloned());
        }

        for obs in &trace.edges {
            let agg = self.edges.entry(obs.edge_id.clone()).or_default();
            if agg.from_node_id.is_empty() {
                agg.from_node_id = obs.from_node_id.clone();
                agg.to_node_id = obs.to_node_id.clone();
                agg.kind = Some(obs.kind);
            }
            agg.transition_count += obs.transition_count;
            agg.trace_count += 1;
            agg.is_loop |= obs.is_loop;
            agg.total_gap_ms += obs.total_gap_ms;
        }

        match self.paths.get_mut(&trace.path_id) {
            Some(path) => path.add(&trace),
            None => {
                self.paths
                    .insert(trace.path_id.clone(), PathAgg::new(trace));
            }
        }
    }

    fn finish(self, revision: u64, last_amended_at_ns: i64) -> ExecutionGraph {
        let (node_map, edge_map, total_spans) = (self.nodes, self.edges, self.spans);
        let mut all_services = self.services;
        let mut nodes: Vec<GraphNode> = node_map
            .into_iter()
            .map(|(node_id, agg)| {
                let avg_duration_ms = if agg.span_count > 0 {
                    agg.total_duration_ms / agg.span_count as f64
                } else {
                    0.0
                };
                GraphNode {
                    node_id,
                    label: agg.label,
                    kind: agg.kind.unwrap_or(NodeKind::Span),
                    services: agg.services.into_iter().collect(),
                    span_count: agg.span_count,
                    trace_count: agg.trace_count,
                    error_count: agg.error_count,
                    avg_duration_ms,
                    total_tokens: agg.total_tokens,
                    total_cost_usd: round_usd(agg.total_cost_usd),
                    is_entry: agg.is_entry,
                    is_exit: agg.is_exit,
                    has_self_loop: agg.has_self_loop,
                    code_context: NodeCodeContext {
                        filepaths: agg.filepaths.into_iter().collect(),
                        functions: agg.functions.into_iter().collect(),
                        namespaces: agg.namespaces.into_iter().collect(),
                        capabilities: agg.capabilities.into_iter().collect(),
                        models: agg.models.into_iter().collect(),
                        tools: agg.tools.into_iter().collect(),
                        span_types: agg.span_types.into_iter().collect(),
                    },
                }
            })
            .collect();

        nodes.sort_by(|a, b| {
            b.trace_count
                .cmp(&a.trace_count)
                .then_with(|| b.span_count.cmp(&a.span_count))
                .then_with(|| a.node_id.cmp(&b.node_id))
        });

        let mut edges: Vec<GraphEdge> = edge_map
            .into_iter()
            .map(|(edge_id, agg)| {
                let avg_gap_ms = if agg.transition_count > 0 {
                    agg.total_gap_ms / agg.transition_count as f64
                } else {
                    0.0
                };
                GraphEdge {
                    edge_id,
                    from_node_id: agg.from_node_id,
                    to_node_id: agg.to_node_id,
                    kind: agg.kind.unwrap_or(EdgeKind::Next),
                    transition_count: agg.transition_count,
                    trace_count: agg.trace_count,
                    is_loop: agg.is_loop,
                    avg_gap_ms,
                }
            })
            .collect();

        edges.sort_by(|a, b| {
            b.transition_count
                .cmp(&a.transition_count)
                .then_with(|| b.trace_count.cmp(&a.trace_count))
                .then_with(|| a.edge_id.cmp(&b.edge_id))
        });

        let mut paths: Vec<GraphPath> = self.paths.into_values().map(PathAgg::finish).collect();

        paths.sort_by(|a, b| {
            b.trace_count
                .cmp(&a.trace_count)
                .then_with(|| b.last_seen_ns.cmp(&a.last_seen_ns))
                .then_with(|| a.path_id.cmp(&b.path_id))
        });

        let node_kinds: HashMap<&str, NodeKind> = nodes
            .iter()
            .map(|n| (n.node_id.as_str(), n.kind))
            .collect();

        let mut entrypoints = BTreeSet::new();
        let mut exits = BTreeSet::new();
        let mut models = BTreeSet::new();
        let mut tools = BTreeSet::new();
        let mut code_files = BTreeSet::new();
        let mut code_functions = BTreeSet::new();
        let mut capabilities = BTreeSet::new();
        let mut loop_nodes = BTreeSet::new();

        for node in &nodes {
            all_services.extend(node.services.iter().cloned());
            if node.is_entry {
                entrypoints.insert(node.node_id.clone());
            }
            if node.is_exit {
                exits.insert(node.node_id.clone());
            }
            if node.has_self_loop {
                loop_nodes.insert(node.node_id.clone());
            }
            if node.kind == NodeKind::Tool {
                tools.insert(node.label.clone());
            }
            models.extend(node.code_context.models.iter().cloned());
            tools.extend(node.code_context.tools.iter().cloned());
            code_files.extend(node.code_context.filepaths.iter().cloned());
            code_functions.extend(node.code_context.functions.iter().cloned());
            capabilities.extend(node.code_context.capabilities.iter().cloned());
        }

        for edge in &edges {
            if edge.is_loop {
                let from_is_output = node_kinds.get(edge.from_node_id.as_str()) == Some(&NodeKind::Output);
                let to_is_output = node_kinds.get(edge.to_node_id.as_str()) == Some(&NodeKind::Output);
                if !from_is_output {
                    loop_nodes.insert(edge.from_node_id.clone());
                }
                if !to_is_output {
                    loop_nodes.insert(edge.to_node_id.clone());
                }
            }
        }

        let context = CodebaseContext {
            services: all_services.into_iter().collect(),
            entrypoints: entrypoints.into_iter().collect(),
            exits: exits.into_iter().collect(),
            models: models.into_iter().collect(),
            tools: tools.into_iter().collect(),
            code_files: code_files.into_iter().collect(),
            code_functions: code_functions.into_iter().collect(),
            capabilities: capabilities.into_iter().collect(),
            loop_nodes: loop_nodes.into_iter().collect(),
            total_traces: self.traces,
            total_spans,
            total_paths: paths.len() as u64,
            revision,
            last_amended_at_ns,
        };

        ExecutionGraph {
            nodes,
            edges,
            paths,
            context,
        }
    }
}

/// Traces that took the same steps. The first one names them.
struct PathAgg {
    path: GraphPath,
    durations: Vec<f64>,
    score_sum: f64,
    score_count: u64,
    services: BTreeSet<String>,
    edges_seen: HashSet<String>,
}

impl PathAgg {
    fn new(first: ExtractedTrace) -> Self {
        let mut agg = Self {
            path: GraphPath {
                path_id: first.path_id.clone(),
                signature: first.signature.clone(),
                collapsed_signature: first.collapsed_signature.clone(),
                steps: first.steps.clone(),
                node_ids: first.node_ids.clone(),
                edge_ids: Vec::new(),
                has_loops: false,
                loop_count: 0,
                max_depth: 0,
                services: Vec::new(),
                trace_count: 0,
                error_count: 0,
                avg_duration_ms: 0.0,
                p95_duration_ms: 0.0,
                total_tokens: 0,
                total_cost_usd: 0.0,
                llm_call_count: 0,
                tool_call_count: 0,
                eval_count: 0,
                avg_eval_score: None,
                first_seen_ns: first.start_time_ns,
                last_seen_ns: first.start_time_ns,
            },
            durations: Vec::new(),
            score_sum: 0.0,
            score_count: 0,
            services: BTreeSet::new(),
            edges_seen: HashSet::new(),
        };
        agg.add(&first);
        agg
    }

    fn add(&mut self, trace: &ExtractedTrace) {
        let path = &mut self.path;
        path.trace_count += 1;
        path.error_count += u64::from(trace.status_code == 2);
        path.total_tokens += trace.total_tokens;
        path.total_cost_usd += trace.total_cost_usd;
        path.llm_call_count += trace.llm_calls.len() as u64;
        path.tool_call_count += trace.tool_calls.len() as u64;
        path.eval_count += trace.evals.len() as u64;
        path.first_seen_ns = path.first_seen_ns.min(trace.start_time_ns);
        path.last_seen_ns = path.last_seen_ns.max(trace.start_time_ns);
        path.max_depth = path.max_depth.max(trace.max_depth);
        path.has_loops |= trace.has_loops;
        path.loop_count = path.loop_count.max(trace.loop_count);
        for edge in &trace.edge_ids {
            if self.edges_seen.insert(edge.clone()) {
                path.edge_ids.push(edge.clone());
            }
        }
        self.durations.push(trace.duration_ms);
        self.services.extend(trace.services.iter().cloned());
        for score in trace.evals.iter().filter_map(|eval| eval.score) {
            self.score_sum += score;
            self.score_count += 1;
        }
    }

    fn finish(mut self) -> GraphPath {
        self.path.avg_duration_ms =
            self.durations.iter().sum::<f64>() / self.durations.len() as f64;
        self.path.p95_duration_ms = percentile_95(&mut self.durations);
        self.path.total_cost_usd = round_usd(self.path.total_cost_usd);
        self.path.services = self.services.into_iter().collect();
        self.path.avg_eval_score =
            (self.score_count > 0).then(|| self.score_sum / self.score_count as f64);
        self.path
    }
}

fn percentile_95(values: &mut [f64]) -> f64 {
    if values.is_empty() {
        return 0.0;
    }
    values.sort_by(f64::total_cmp);
    let idx = ((values.len() as f64 * 0.95).ceil() as usize)
        .saturating_sub(1)
        .min(values.len() - 1);
    values[idx]
}

#[derive(Default)]
struct LlmAgg {
    label: String,
    call_count: u64,
    error_count: u64,
    total_duration_ms: f64,
    input_sum: u64,
    input_count: u64,
    output_sum: u64,
    output_count: u64,
    total_cost_usd: f64,
    finish_reasons: BTreeSet<String>,
}

type LlmAggs = BTreeMap<(String, Option<String>), LlmAgg>;

fn add_llm_calls(map: &mut LlmAggs, trace: &ExtractedTrace) {
    for call in &trace.llm_calls {
        let agg = map
            .entry((call.node_id.clone(), call.model.clone()))
            .or_default();
        if agg.label.is_empty() {
            agg.label = call.label.clone();
        }
        agg.call_count += 1;
        if call.error {
            agg.error_count += 1;
        }
        agg.total_duration_ms += call.duration_ms;
        if let Some(inp) = call.input_tokens {
            agg.input_sum += inp;
            agg.input_count += 1;
        }
        if let Some(out) = call.output_tokens {
            agg.output_sum += out;
            agg.output_count += 1;
        }
        agg.total_cost_usd += call.cost_usd;
        agg.finish_reasons.extend(call.finish_reasons.iter().cloned());
    }
}

fn llm_call_summaries(map: LlmAggs) -> Vec<PathLlmCallSummary> {
    let mut list: Vec<PathLlmCallSummary> = map
        .into_iter()
        .map(|((node_id, model), agg)| PathLlmCallSummary {
            node_id,
            label: agg.label,
            model,
            call_count: agg.call_count,
            error_count: agg.error_count,
            avg_duration_ms: if agg.call_count > 0 {
                agg.total_duration_ms / agg.call_count as f64
            } else {
                0.0
            },
            avg_input_tokens: if agg.input_count > 0 {
                Some(agg.input_sum as f64 / agg.input_count as f64)
            } else {
                None
            },
            avg_output_tokens: if agg.output_count > 0 {
                Some(agg.output_sum as f64 / agg.output_count as f64)
            } else {
                None
            },
            total_cost_usd: round_usd(agg.total_cost_usd),
            finish_reasons: agg.finish_reasons.into_iter().collect(),
        })
        .collect();

    list.sort_by(|a, b| {
        b.call_count
            .cmp(&a.call_count)
            .then_with(|| a.node_id.cmp(&b.node_id))
            .then_with(|| a.model.cmp(&b.model))
    });
    list
}

#[derive(Default)]
struct ToolAgg {
    tool_name: String,
    call_count: u64,
    error_count: u64,
    total_duration_ms: f64,
}

fn add_tool_calls(map: &mut BTreeMap<String, ToolAgg>, trace: &ExtractedTrace) {
    for call in &trace.tool_calls {
        let agg = map.entry(call.node_id.clone()).or_default();
        if agg.tool_name.is_empty() {
            agg.tool_name = call.tool_name.clone();
        }
        agg.call_count += 1;
        if call.error {
            agg.error_count += 1;
        }
        agg.total_duration_ms += call.duration_ms;
    }
}

fn tool_call_summaries(map: BTreeMap<String, ToolAgg>) -> Vec<PathToolCallSummary> {
    let mut list: Vec<PathToolCallSummary> = map
        .into_iter()
        .map(|(node_id, agg)| PathToolCallSummary {
            node_id,
            tool_name: agg.tool_name,
            call_count: agg.call_count,
            error_count: agg.error_count,
            avg_duration_ms: if agg.call_count > 0 {
                agg.total_duration_ms / agg.call_count as f64
            } else {
                0.0
            },
        })
        .collect();

    list.sort_by(|a, b| {
        b.call_count
            .cmp(&a.call_count)
            .then_with(|| a.node_id.cmp(&b.node_id))
    });
    list
}

#[derive(Default)]
struct EvalAgg {
    count: u64,
    passed_count: u64,
    failed_count: u64,
    score_sum: f64,
    score_count: u64,
}

type EvalAggs = BTreeMap<(EvalKind, String), EvalAgg>;

fn add_evals(map: &mut EvalAggs, trace: &ExtractedTrace) {
    for ev in &trace.evals {
        let agg = map.entry((ev.kind, ev.name.clone())).or_default();
        agg.count += 1;
        match ev.passed {
            Some(true) => agg.passed_count += 1,
            Some(false) => agg.failed_count += 1,
            None => {}
        }
        if let Some(score) = ev.score {
            agg.score_sum += score;
            agg.score_count += 1;
        }
    }
}

fn eval_summaries(map: EvalAggs) -> Vec<PathEvalSummary> {
    let mut list: Vec<PathEvalSummary> = map
        .into_iter()
        .map(|((kind, name), agg)| PathEvalSummary {
            name,
            kind,
            count: agg.count,
            passed_count: agg.passed_count,
            failed_count: agg.failed_count,
            avg_score: if agg.score_count > 0 {
                Some(agg.score_sum / agg.score_count as f64)
            } else {
                None
            },
        })
        .collect();

    list.sort_by(|a, b| b.count.cmp(&a.count).then_with(|| a.name.cmp(&b.name)));
    list
}

#[derive(Default)]
struct CodeContextAgg {
    services: BTreeSet<String>,
    files: BTreeSet<String>,
    functions: BTreeSet<String>,
    capabilities: BTreeSet<String>,
    models: BTreeSet<String>,
    tools: BTreeSet<String>,
}

impl CodeContextAgg {
    fn add(&mut self, trace: &ExtractedTrace) {
        self.services.extend(trace.services.iter().cloned());
        for node in &trace.nodes {
            let code = &node.code_context;
            self.services.extend(node.services.iter().cloned());
            self.files.extend(code.filepaths.iter().cloned());
            self.functions.extend(code.functions.iter().cloned());
            self.capabilities.extend(code.capabilities.iter().cloned());
            self.models.extend(code.models.iter().cloned());
            self.tools.extend(code.tools.iter().cloned());
            if node.kind == NodeKind::Tool {
                self.tools.insert(node.label.clone());
            }
        }
    }

    fn finish(self) -> PathCodeContext {
        PathCodeContext {
            services: self.services.into_iter().collect(),
            files: self.files.into_iter().collect(),
            functions: self.functions.into_iter().collect(),
            capabilities: self.capabilities.into_iter().collect(),
            models: self.models.into_iter().collect(),
            tools: self.tools.into_iter().collect(),
        }
    }
}

fn build_trace_eval_summary(trace: &ExtractedTrace) -> Option<PathTraceEvalSummary> {
    if trace.evals.is_empty() {
        return None;
    }
    let mut passed_count = 0u64;
    let mut failed_count = 0u64;
    let mut score_sum = 0.0f64;
    let mut score_count = 0u64;

    for ev in &trace.evals {
        match ev.passed {
            Some(true) => passed_count += 1,
            Some(false) => failed_count += 1,
            None => {}
        }
        if let Some(score) = ev.score {
            score_sum += score;
            score_count += 1;
        }
    }

    Some(PathTraceEvalSummary {
        count: trace.evals.len() as u64,
        passed_count,
        failed_count,
        avg_score: if score_count > 0 {
            Some(score_sum / score_count as f64)
        } else {
            None
        },
    })
}

pub(crate) fn now_ns() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_nanos() as i64)
        .unwrap_or_default()
}
