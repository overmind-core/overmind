//! The telemetry store: files that never change, and the list of them in Postgres.
//!
//! DuckLake keeps the list. A file holds a slice of time with the rows of every project in it,
//! sorted by project and then newest first, as most lists are. So a query opens the files of its
//! time range and reads the part of one project. Any number of processes read the store. One
//! writes at a time (`load.rs`).

use std::{
    ops::Deref,
    sync::{Arc, Mutex, MutexGuard},
    time::Duration,
};

use anyhow::{Context, Result};
use duckdb::Connection;
use percent_encoding::percent_decode_str;
use url::Url;

const READERS: usize = 8;

/// Where Postgres keeps the list of files. DuckDB gets it as a secret, because it repeats a
/// connection string, with its password, in errors.
#[derive(Clone)]
pub struct Catalog {
    host: String,
    port: u16,
    database: String,
    user: String,
    password: String,
    /// Holds the tables of DuckLake, beside Django's own.
    schema: String,
}

impl Catalog {
    pub fn from_url(database_url: &str, schema: &str) -> Result<Self> {
        let url = Url::parse(database_url).context("reading the database URL")?;
        let decoded = |text: &str| percent_decode_str(text).decode_utf8_lossy().into_owned();
        Ok(Self {
            host: url.host_str().context("the database URL has no host")?.to_string(),
            port: url.port().unwrap_or(5432),
            database: decoded(url.path().trim_start_matches('/')),
            user: decoded(url.username()),
            password: decoded(url.password().unwrap_or_default()),
            schema: schema.to_string(),
        })
    }
}

#[derive(Clone)]
pub struct LakeConfig {
    pub catalog: Catalog,
    /// Where the files lie: a folder, or another location that DuckDB can write to.
    pub location: String,
    /// What all queries together may use before they spill to the local disk.
    pub memory_bytes: Option<u64>,
}

/// The columns of `spans`: everything a list, a filter or a chart reads.
pub(crate) const SPAN_COLUMNS: &str = "project, trace_id, span_id, parent_span_id, name, kind, \
    start_ns, end_ns, duration_ns, status_code, status_message, service_name, span_type, \
    operation, tool, capability_id, capability_name, own_capability, conversation_id, group_key, \
    model, total_tokens, input_tokens, output_tokens, cache_read_tokens, cost, \
    connector_credential, connector_agent, connector_version, incomplete_ancestry, \
    source_trace_id, bytes, received_at_ms";

/// The columns of `bodies`: the texts of a span, read only for whole spans.
pub(crate) const BODY_COLUMNS: &str = "project, trace_id, span_id, start_ns, whole_message, \
    scope_name, scope_version, resource_attrs, attributes, events, links";

const TABLES: &str = "
CREATE TABLE spans (
    project UUID NOT NULL,
    trace_id VARCHAR NOT NULL,
    span_id VARCHAR NOT NULL,
    parent_span_id VARCHAR,
    name VARCHAR NOT NULL,
    kind INTEGER NOT NULL,
    start_ns BIGINT NOT NULL,
    end_ns BIGINT NOT NULL,
    duration_ns BIGINT NOT NULL,
    status_code INTEGER NOT NULL,
    status_message VARCHAR NOT NULL,
    service_name VARCHAR NOT NULL,
    span_type VARCHAR NOT NULL,
    operation VARCHAR NOT NULL,
    tool VARCHAR,
    capability_id VARCHAR,
    capability_name VARCHAR NOT NULL,
    own_capability VARCHAR,
    conversation_id VARCHAR,
    group_key VARCHAR NOT NULL,
    model VARCHAR,
    total_tokens BIGINT,
    input_tokens BIGINT,
    output_tokens BIGINT,
    cache_read_tokens BIGINT,
    cost DOUBLE,
    connector_credential VARCHAR,
    connector_agent VARCHAR,
    connector_version BIGINT,
    incomplete_ancestry BOOLEAN NOT NULL,
    source_trace_id VARCHAR,
    bytes BIGINT NOT NULL,
    received_at_ms BIGINT NOT NULL,
    -- `md5_number_lower(trace_id)`. To find or count traces by this number takes a quarter of the
    -- time that it takes by the ID.
    trace_key UBIGINT NOT NULL
);

CREATE TABLE bodies (
    project UUID NOT NULL,
    trace_id VARCHAR NOT NULL,
    span_id VARCHAR NOT NULL,
    start_ns BIGINT NOT NULL,
    whole_message VARCHAR,
    scope_name VARCHAR NOT NULL,
    scope_version VARCHAR NOT NULL,
    resource_attrs VARCHAR NOT NULL,
    attributes VARCHAR NOT NULL,
    events VARCHAR NOT NULL,
    links VARCHAR NOT NULL
);

CREATE TABLE traces (
    project UUID NOT NULL,
    trace_id VARCHAR NOT NULL,
    trace_key UBIGINT NOT NULL,
    span_id VARCHAR NOT NULL,
    parent_span_id VARCHAR,
    name VARCHAR NOT NULL,
    kind INTEGER NOT NULL,
    start_ns BIGINT NOT NULL,
    end_ns BIGINT NOT NULL,
    duration_ns BIGINT NOT NULL,
    status_code INTEGER NOT NULL,
    status_message VARCHAR NOT NULL,
    service_name VARCHAR NOT NULL,
    span_type VARCHAR NOT NULL,
    operation VARCHAR NOT NULL,
    capability_id VARCHAR,
    capability_name VARCHAR NOT NULL,
    conversation_id VARCHAR,
    received_at_ms BIGINT NOT NULL,
    first_ns BIGINT NOT NULL,
    last_ns BIGINT NOT NULL,
    ended_ns BIGINT NOT NULL,
    spans BIGINT NOT NULL,
    failed BOOLEAN NOT NULL,
    model VARCHAR,
    -- Each one between two line feeds. A search in a text is four times as fast as in a list.
    models VARCHAR NOT NULL,
    capabilities VARCHAR NOT NULL,
    conversations VARCHAR[] NOT NULL,
    total_tokens BIGINT,
    cost DOUBLE,
    cache_read_tokens BIGINT,
    bytes BIGINT NOT NULL,
    last_received_ms BIGINT NOT NULL
);

-- One row for each conversation, from the rows of its traces.
CREATE TABLE sessions (
    project UUID NOT NULL,
    conversation VARCHAR NOT NULL,
    -- `md5_number_lower(trim(conversation))`
    session_key UBIGINT NOT NULL,
    first_ns BIGINT NOT NULL,
    last_ns BIGINT NOT NULL,
    ended_ns BIGINT NOT NULL,
    traces BIGINT NOT NULL,
    spans BIGINT NOT NULL,
    capability_id VARCHAR,
    capabilities VARCHAR NOT NULL,
    model VARCHAR,
    total_tokens BIGINT,
    cost DOUBLE,
    cache_read_tokens BIGINT,
    -- The mean of its traces that have one.
    score DOUBLE
);

CREATE TABLE scores (
    project UUID NOT NULL,
    trace_id VARCHAR NOT NULL,
    span_id VARCHAR,
    start_ns BIGINT NOT NULL,
    is_root BOOLEAN NOT NULL,
    capability_id VARCHAR,
    score DOUBLE,
    passed BOOLEAN,
    checks STRUCT(name VARCHAR, score DOUBLE)[] NOT NULL,
    metrics VARCHAR NOT NULL,
    reason VARCHAR NOT NULL,
    fingerprint VARCHAR NOT NULL,
    span_count INTEGER,
    created_at_ms BIGINT NOT NULL
);

CREATE TABLE logs (
    project UUID NOT NULL,
    time_ns BIGINT NOT NULL,
    observed_time_ns BIGINT NOT NULL,
    trace_id VARCHAR,
    span_id VARCHAR,
    severity_number INTEGER NOT NULL,
    severity_text VARCHAR NOT NULL,
    body VARCHAR NOT NULL,
    service_name VARCHAR NOT NULL,
    resource_attrs VARCHAR NOT NULL,
    scope_name VARCHAR NOT NULL,
    scope_version VARCHAR NOT NULL,
    attributes VARCHAR NOT NULL,
    received_at_ms BIGINT NOT NULL
);

CREATE TABLE metric_points (
    project UUID NOT NULL,
    metric_name VARCHAR NOT NULL,
    description VARCHAR NOT NULL,
    unit VARCHAR NOT NULL,
    metric_type VARCHAR NOT NULL,
    temporality VARCHAR,
    is_monotonic BOOLEAN,
    service_name VARCHAR NOT NULL,
    resource_attrs VARCHAR NOT NULL,
    scope_name VARCHAR NOT NULL,
    scope_version VARCHAR NOT NULL,
    attributes VARCHAR NOT NULL,
    start_time_ns BIGINT,
    time_ns BIGINT NOT NULL,
    int_value BIGINT,
    double_value DOUBLE,
    count BIGINT,
    sum DOUBLE,
    min DOUBLE,
    max DOUBLE,
    buckets VARCHAR,
    received_at_ms BIGINT NOT NULL,
    trace_id VARCHAR,
    span_id VARCHAR
);

-- One row: the number of the last commit, and the inbox rows that it holds.
CREATE TABLE loads (seq BIGINT NOT NULL, ids BIGINT[] NOT NULL);
INSERT INTO loads VALUES (0, []);

ALTER TABLE spans SET SORTED BY (project, start_ns DESC);
ALTER TABLE bodies SET SORTED BY (project, start_ns DESC);
ALTER TABLE traces SET SORTED BY (project, start_ns DESC);
ALTER TABLE sessions SET SORTED BY (project, ended_ns DESC);
ALTER TABLE scores SET SORTED BY (project, start_ns DESC);
ALTER TABLE logs SET SORTED BY (project, time_ns DESC);
ALTER TABLE metric_points SET SORTED BY (project, time_ns DESC);
";

/// A row group is what a query reads at least. A body can be long, so few of them go together.
/// The one row of `loads` stays in Postgres: it changes with every commit.
const OPTIONS: &str = "
CALL lake.set_option('parquet_compression', 'zstd');
CALL lake.set_option('parquet_row_group_size', 32768);
CALL lake.set_option('parquet_row_group_size', 2048, table_name => 'bodies');
CALL lake.set_option('data_inlining_row_limit', 10, table_name => 'loads');
";

#[derive(Clone)]
pub struct Lake {
    writer: Arc<Mutex<Connection>>,
    /// Only makes other connections: the writer is busy for a whole commit.
    spare: Arc<Mutex<Connection>>,
    readers: Arc<Mutex<Vec<Connection>>>,
    pub(crate) memory_bytes: u64,
}

impl Lake {
    pub fn open(config: &LakeConfig) -> Result<Self> {
        // Collectors that start together on a new database all make its schema and tables. One of
        // them succeeds, and the others find these the next time.
        let mut tries = 1;
        let conn = loop {
            match connect(config) {
                Err(error) if tries < 3 => {
                    tracing::warn!(?error, "the telemetry store did not open; it is tried again");
                    tries += 1;
                    std::thread::sleep(Duration::from_secs(1));
                }
                opened => break opened?,
            }
        };
        Ok(Self {
            spare: Arc::new(Mutex::new(conn.try_clone()?)),
            writer: Arc::new(Mutex::new(conn)),
            readers: Arc::default(),
            memory_bytes: config.memory_bytes.unwrap_or(1 << 30),
        })
    }

    /// The one connection that writes. A process that reads only never takes it.
    pub(crate) fn writer(&self) -> MutexGuard<'_, Connection> {
        lock(&self.writer)
    }

    pub fn reader(&self) -> Result<Reader<'_>> {
        let pooled = lock(&self.readers).pop();
        let conn = match pooled {
            Some(conn) => conn,
            None => {
                let conn = lock(&self.spare).try_clone()?;
                conn.execute_batch("USE lake")?;
                conn
            }
        };
        Ok(Reader { conn: Some(conn), pool: &self.readers })
    }

    /// Fails once DuckDB has given up on this process, which only a restart repairs. It does not
    /// ask Postgres: a restart does not bring a database back.
    pub fn check_health(&self) -> Result<()> {
        Ok(self.reader()?.execute_batch("SELECT 1")?)
    }
}

/// A connection that goes back to the pool when it is dropped.
pub struct Reader<'a> {
    conn: Option<Connection>,
    pool: &'a Mutex<Vec<Connection>>,
}

impl Deref for Reader<'_> {
    type Target = Connection;

    fn deref(&self) -> &Connection {
        self.conn.as_ref().expect("a reader holds its connection until it is dropped")
    }
}

impl Drop for Reader<'_> {
    fn drop(&mut self) {
        // One that failed inside a transaction would stay on its old snapshot.
        let conn = self.conn.take().filter(Connection::is_autocommit);
        let mut pool = lock(self.pool);
        if pool.len() < READERS {
            pool.extend(conn);
        }
    }
}

fn lock<T>(mutex: &Mutex<T>) -> MutexGuard<'_, T> {
    mutex.lock().unwrap_or_else(|poisoned| poisoned.into_inner())
}

fn quoted(text: &str) -> String {
    format!("'{}'", text.replace('\'', "''"))
}

fn settings(config: &LakeConfig) -> String {
    let spill = std::env::temp_dir().join(format!("telemetry-{}", std::process::id()));
    let memory = config
        .memory_bytes
        .map_or_else(String::new, |bytes| format!("SET memory_limit = '{bytes}B';"));
    // The image names the folder of its extensions, because a deployment can give it another home.
    let extensions = std::env::var("DUCKDB_EXTENSION_DIRECTORY")
        .map_or_else(|_| String::new(), |folder| {
            format!("SET extension_directory = {};", quoted(&folder))
        });
    format!(
        "SET preserve_insertion_order = false;
         SET parquet_metadata_cache = true;
         SET temp_directory = {};
         {extensions}
         {memory}",
        quoted(&spill.to_string_lossy())
    )
}

fn connect(config: &LakeConfig) -> Result<Connection> {
    let conn = Connection::open_in_memory()?;
    conn.execute_batch(&settings(config)).context("configuring duckdb")?;
    // `scripts/install_duckdb.sh` installed them. Nothing is downloaded at a start.
    conn.execute_batch("LOAD ducklake; LOAD postgres;").context("loading the ducklake extensions")?;
    attach(&conn, config).context("opening the list of telemetry files")?;
    Ok(conn)
}

fn attach(conn: &Connection, config: &LakeConfig) -> Result<()> {
    let Catalog { host, port, database, user, password, schema } = &config.catalog;
    conn.execute_batch(&format!(
        "CREATE SECRET catalog (TYPE postgres, HOST {}, PORT {port}, DATABASE {}, USER {},
             PASSWORD {});
         ATTACH '' AS catalog (TYPE postgres, SECRET catalog);
         CALL postgres_execute('catalog', 'CREATE SCHEMA IF NOT EXISTS {schema}');
         DETACH catalog;
         ATTACH 'ducklake:postgres:' AS lake (DATA_PATH {}, META_SCHEMA '{schema}',
             META_SECRET 'catalog', DATA_INLINING_ROW_LIMIT 0);
         USE lake;",
        quoted(host),
        quoted(database),
        quoted(user),
        quoted(password),
        quoted(&config.location),
    ))?;
    let has_tables = || -> Result<bool> {
        let found = "SELECT count(*) > 0 FROM duckdb_tables()
                     WHERE database_name = 'lake' AND table_name = 'loads'";
        Ok(conn.query_row(found, [], |row| row.get(0))?)
    };
    if has_tables()? {
        return Ok(());
    }
    let made = conn.execute_batch(&format!("BEGIN; {TABLES} COMMIT; {OPTIONS}"));
    if made.is_err() {
        // Another process that started at the same time made them.
        let _ = conn.execute_batch("ROLLBACK");
        if has_tables()? {
            return Ok(());
        }
    }
    made.context("creating the telemetry tables")
}
