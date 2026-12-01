use std::{
    collections::HashMap,
    path::Path,
    sync::{Arc, Mutex, RwLock},
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};

use anyhow::Context;
use rusqlite::{Connection, OptionalExtension, params};

use crate::{
    crypto::{
        generate_api_key, generate_secret_hex, generate_session_token, hash_password, sha256_hex,
        verify_password,
    },
    model::{
        ApiKeyScope, ControlPlaneError, CreatedApiKey, MemberRole, Project, ProjectApiKey,
        ProjectMember, Result, Session, User, VerifiedApiKey, is_valid_slug, new_ulid,
        normalize_ulid, slugify,
    },
};

// Pure ULID schema with ZERO foreign keys (referential checks live in ControlPlaneStore).
// Kept byte-for-byte identical to pkg/controlplane/store.go.
const SCHEMA: &str = "
PRAGMA foreign_keys = OFF;

CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,
    email TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    display_name TEXT NOT NULL,
    created_at_ms INTEGER NOT NULL,
    disabled_at_ms INTEGER
);

CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    expires_at_ms INTEGER NOT NULL,
    revoked_at_ms INTEGER,
    created_at_ms INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS sessions_user_idx ON sessions (user_id);

CREATE TABLE IF NOT EXISTS projects (
    id TEXT PRIMARY KEY,
    slug TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    owner_user_id TEXT NOT NULL,
    created_at_ms INTEGER NOT NULL,
    deleted_at_ms INTEGER
);
CREATE INDEX IF NOT EXISTS projects_owner_idx ON projects (owner_user_id);

CREATE TABLE IF NOT EXISTS project_members (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    role TEXT NOT NULL,
    created_at_ms INTEGER NOT NULL,
    UNIQUE (project_id, user_id)
);
CREATE INDEX IF NOT EXISTS project_members_user_idx ON project_members (user_id);

CREATE TABLE IF NOT EXISTS project_api_keys (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    name TEXT NOT NULL,
    key_prefix TEXT NOT NULL,
    key_hash TEXT NOT NULL UNIQUE,
    scopes TEXT NOT NULL,
    revoked_at_ms INTEGER,
    last_used_at_ms INTEGER,
    created_at_ms INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS project_api_keys_project_idx ON project_api_keys (project_id);
";

const DEFAULT_SESSION_TTL_MS: i64 = 30 * 24 * 60 * 60 * 1000;
const DEFAULT_API_KEY_CACHE_TTL: Duration = Duration::from_secs(30);
const SYSTEM_OWNER_ULID: &str = "00000000000000000000000000";

struct CachedApiKey {
    verified: VerifiedApiKey,
    expires_at: Instant,
}

#[derive(Clone)]
pub struct ControlPlaneStore {
    conn: Arc<Mutex<Connection>>,
    api_key_cache: Arc<RwLock<HashMap<String, CachedApiKey>>>,
    cache_ttl: Duration,
}

fn lock_conn(m: &Mutex<Connection>) -> std::sync::MutexGuard<'_, Connection> {
    m.lock().unwrap_or_else(|p| p.into_inner())
}

fn now_ms() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis() as i64)
        .unwrap_or(0)
}

fn normalize_email(raw: &str) -> Result<String> {
    let email = raw.trim().to_ascii_lowercase();
    if email.is_empty() || !email.contains('@') || email.len() > 254 {
        return Err(ControlPlaneError::InvalidArgument(format!(
            "invalid email address: {raw}"
        )));
    }
    Ok(email)
}

fn format_scopes(scopes: &[ApiKeyScope]) -> Result<String> {
    if scopes.is_empty() {
        return Err(ControlPlaneError::InvalidArgument(
            "api key must have at least one scope".into(),
        ));
    }
    let mut unique = Vec::new();
    for &s in scopes {
        if !unique.contains(&s) {
            unique.push(s);
        }
    }
    Ok(unique
        .iter()
        .map(|s| s.as_str())
        .collect::<Vec<_>>()
        .join(","))
}

fn parse_scopes(raw: &str) -> Result<Vec<ApiKeyScope>> {
    raw.split(',')
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(ApiKeyScope::parse)
        .collect()
}

fn map_sqlite_err(err: rusqlite::Error) -> ControlPlaneError {
    if let rusqlite::Error::SqliteFailure(code, _) = &err
        && code.code == rusqlite::ErrorCode::ConstraintViolation
    {
        return ControlPlaneError::Conflict(err.to_string());
    }
    ControlPlaneError::Storage(err.into())
}

impl ControlPlaneStore {
    pub fn open(path: impl AsRef<Path>) -> Result<Self> {
        let path = path.as_ref();
        if let Some(parent) = path.parent()
            && !parent.as_os_str().is_empty()
        {
            std::fs::create_dir_all(parent)
                .with_context(|| format!("creating controlplane directory {parent:?}"))?;
        }
        let conn = Connection::open(path)
            .with_context(|| format!("opening controlplane sqlite at {path:?}"))?;
        Self::init(conn)
    }

    pub fn in_memory() -> Result<Self> {
        let conn = Connection::open_in_memory().context("opening in-memory controlplane sqlite")?;
        Self::init(conn)
    }

    fn init(conn: Connection) -> Result<Self> {
        conn.execute_batch(
            "PRAGMA journal_mode = WAL;
             PRAGMA synchronous = NORMAL;
             PRAGMA busy_timeout = 5000;
             PRAGMA foreign_keys = OFF;",
        )
        .context("configuring controlplane sqlite pragmas")?;
        conn.execute_batch(SCHEMA)
            .context("creating controlplane schema")?;
        ensure_clerk_column(&conn).context("migrating users.clerk_user_id")?;
        Ok(Self {
            conn: Arc::new(Mutex::new(conn)),
            api_key_cache: Arc::new(RwLock::new(HashMap::new())),
            cache_ttl: DEFAULT_API_KEY_CACHE_TTL,
        })
    }
}

fn ensure_clerk_column(conn: &Connection) -> anyhow::Result<()> {
    let mut stmt = conn.prepare("PRAGMA table_info(users)")?;
    let columns = stmt
        .query_map([], |row| row.get::<_, String>(1))?
        .collect::<std::result::Result<Vec<_>, _>>()?;
    if !columns.iter().any(|name| name == "clerk_user_id") {
        conn.execute("ALTER TABLE users ADD COLUMN clerk_user_id TEXT", [])?;
    }
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS users_clerk_user_id_idx
         ON users (clerk_user_id)
         WHERE clerk_user_id IS NOT NULL",
        [],
    )?;
    Ok(())
}

fn read_user(row: &rusqlite::Row<'_>) -> rusqlite::Result<User> {
    Ok(User {
        id: row.get(0)?,
        email: row.get(1)?,
        display_name: row.get(2)?,
        created_at_ms: row.get(3)?,
        disabled_at_ms: row.get(4)?,
    })
}

impl ControlPlaneStore {

    pub fn with_api_key_cache_ttl(mut self, ttl: Duration) -> Self {
        self.cache_ttl = ttl;
        self
    }

    // -------------------------------------------------------------------------
    // Users & Authentication
    // -------------------------------------------------------------------------

    pub fn register_user(&self, email: &str, password: &str, display_name: &str) -> Result<User> {
        let email = normalize_email(email)?;
        let display_name = display_name.trim().to_string();
        let display_name = if display_name.is_empty() {
            email
                .split('@')
                .next()
                .unwrap_or("user")
                .to_string()
        } else {
            display_name
        };
        let password_hash = hash_password(password)?;
        let id = new_ulid();
        let created_at_ms = now_ms();

        let conn = lock_conn(&self.conn);
        conn.execute(
            "INSERT INTO users (id, email, password_hash, display_name, created_at_ms, disabled_at_ms)
             VALUES (?1, ?2, ?3, ?4, ?5, NULL)",
            params![id, email, password_hash, display_name, created_at_ms],
        )
        .map_err(map_sqlite_err)?;

        Ok(User {
            id,
            email,
            display_name,
            created_at_ms,
            disabled_at_ms: None,
        })
    }

    pub fn authenticate_user(&self, email: &str, password: &str) -> Result<User> {
        let email = normalize_email(email)?;
        let conn = lock_conn(&self.conn);
        let row: Option<(String, String, String, String, i64, Option<i64>)> = conn
            .query_row(
                "SELECT id, email, password_hash, display_name, created_at_ms, disabled_at_ms
                 FROM users
                 WHERE email = ?1",
                params![email],
                |r| {
                    Ok((
                        r.get(0)?,
                        r.get(1)?,
                        r.get(2)?,
                        r.get(3)?,
                        r.get(4)?,
                        r.get(5)?,
                    ))
                },
            )
            .optional()
            .map_err(map_sqlite_err)?;

        let Some((id, email, password_hash, display_name, created_at_ms, disabled_at_ms)) = row
        else {
            return Err(ControlPlaneError::Unauthorized(
                "invalid email or password".into(),
            ));
        };
        if disabled_at_ms.is_some() {
            return Err(ControlPlaneError::Unauthorized(
                "user account is disabled".into(),
            ));
        }
        if !verify_password(password, &password_hash) {
            return Err(ControlPlaneError::Unauthorized(
                "invalid email or password".into(),
            ));
        }

        Ok(User {
            id,
            email,
            display_name,
            created_at_ms,
            disabled_at_ms,
        })
    }

    pub fn get_user(&self, user_id: &str) -> Result<Option<User>> {
        let user_id = normalize_ulid(user_id)?;
        let conn = lock_conn(&self.conn);
        conn.query_row(
            "SELECT id, email, display_name, created_at_ms, disabled_at_ms
             FROM users
             WHERE id = ?1",
            params![user_id],
            |r| {
                Ok(User {
                    id: r.get(0)?,
                    email: r.get(1)?,
                    display_name: r.get(2)?,
                    created_at_ms: r.get(3)?,
                    disabled_at_ms: r.get(4)?,
                })
            },
        )
        .optional()
        .map_err(map_sqlite_err)
    }

    pub fn get_user_by_email(&self, email: &str) -> Result<Option<User>> {
        let email = normalize_email(email)?;
        let conn = lock_conn(&self.conn);
        conn.query_row(
            "SELECT id, email, display_name, created_at_ms, disabled_at_ms
             FROM users
             WHERE email = ?1",
            params![email],
            |r| {
                Ok(User {
                    id: r.get(0)?,
                    email: r.get(1)?,
                    display_name: r.get(2)?,
                    created_at_ms: r.get(3)?,
                    disabled_at_ms: r.get(4)?,
                })
            },
        )
        .optional()
        .map_err(map_sqlite_err)
    }

    pub fn get_user_by_clerk_id(&self, clerk_user_id: &str) -> Result<Option<User>> {
        let clerk_user_id = clerk_user_id.trim();
        if clerk_user_id.is_empty() {
            return Ok(None);
        }
        let conn = lock_conn(&self.conn);
        conn.query_row(
            "SELECT id, email, display_name, created_at_ms, disabled_at_ms
             FROM users
             WHERE clerk_user_id = ?1",
            params![clerk_user_id],
            read_user,
        )
        .optional()
        .map_err(map_sqlite_err)
    }

    pub fn link_clerk_user(&self, user_id: &str, clerk_user_id: &str) -> Result<()> {
        let user_id = normalize_ulid(user_id)?;
        let clerk_user_id = clerk_user_id.trim();
        if clerk_user_id.is_empty() {
            return Err(ControlPlaneError::InvalidArgument(
                "clerk user id is empty".into(),
            ));
        }
        let conn = lock_conn(&self.conn);
        let updated = conn
            .execute(
                "UPDATE users SET clerk_user_id = ?1 WHERE id = ?2 AND disabled_at_ms IS NULL",
                params![clerk_user_id, user_id],
            )
            .map_err(map_sqlite_err)?;
        if updated == 0 {
            return Err(ControlPlaneError::NotFound(format!("user {user_id}")));
        }
        Ok(())
    }

    /// Creates a user that can sign in through Clerk. The password is random, so
    /// password login does not know it.
    pub fn create_clerk_user(
        &self,
        email: &str,
        display_name: &str,
        clerk_user_id: &str,
    ) -> Result<User> {
        let user = self.register_user(email, &generate_secret_hex(), display_name)?;
        self.link_clerk_user(&user.id, clerk_user_id)?;
        Ok(user)
    }

    /// Ensures `email` exists and is an owner of every project.
    pub fn ensure_superuser(&self, email: &str) -> Result<User> {
        let user = match self.get_user_by_email(email)? {
            Some(user) if user.disabled_at_ms.is_none() => user,
            Some(_) => {
                return Err(ControlPlaneError::Unauthorized(
                    "superuser is disabled".into(),
                ));
            }
            None => self.register_user(email, &generate_secret_hex(), "Superuser")?,
        };
        for project in self.list_all_projects()? {
            self.add_member(&project.id, &user.id, MemberRole::Owner)?;
        }
        Ok(user)
    }

    pub fn create_session(
        &self,
        user_id: &str,
        ttl_ms: Option<i64>,
    ) -> Result<(Session, String)> {
        let user_id = normalize_ulid(user_id)?;
        let id = new_ulid();
        let raw_token = generate_session_token();
        let token_hash = sha256_hex(&raw_token);
        let created_at_ms = now_ms();
        let expires_at_ms = created_at_ms + ttl_ms.unwrap_or(DEFAULT_SESSION_TTL_MS).max(60_000);

        let conn = lock_conn(&self.conn);
        let exists: Option<i64> = conn
            .query_row(
                "SELECT 1 FROM users WHERE id = ?1 AND disabled_at_ms IS NULL",
                params![user_id],
                |r| r.get(0),
            )
            .optional()
            .map_err(map_sqlite_err)?;
        if exists.is_none() {
            return Err(ControlPlaneError::NotFound(format!("user {user_id}")));
        }

        conn.execute(
            "INSERT INTO sessions (id, user_id, token_hash, expires_at_ms, revoked_at_ms, created_at_ms)
             VALUES (?1, ?2, ?3, ?4, NULL, ?5)",
            params![id, user_id, token_hash, expires_at_ms, created_at_ms],
        )
        .map_err(map_sqlite_err)?;

        Ok((
            Session {
                id,
                user_id,
                expires_at_ms,
                revoked_at_ms: None,
                created_at_ms,
            },
            raw_token,
        ))
    }

    pub fn verify_session(&self, raw_token: &str) -> Result<Option<(Session, User)>> {
        let trimmed = raw_token.trim();
        if trimmed.is_empty() {
            return Ok(None);
        }
        let token_hash = sha256_hex(trimmed);
        let now = now_ms();
        let conn = lock_conn(&self.conn);

        let sess: Option<Session> = conn
            .query_row(
                "SELECT id, user_id, expires_at_ms, revoked_at_ms, created_at_ms
                 FROM sessions
                 WHERE token_hash = ?1",
                params![token_hash],
                |r| {
                    Ok(Session {
                        id: r.get(0)?,
                        user_id: r.get(1)?,
                        expires_at_ms: r.get(2)?,
                        revoked_at_ms: r.get(3)?,
                        created_at_ms: r.get(4)?,
                    })
                },
            )
            .optional()
            .map_err(map_sqlite_err)?;

        let Some(sess) = sess else {
            return Ok(None);
        };
        if sess.revoked_at_ms.is_some() || sess.expires_at_ms <= now {
            return Ok(None);
        }

        let user: Option<User> = conn
            .query_row(
                "SELECT id, email, display_name, created_at_ms, disabled_at_ms
                 FROM users
                 WHERE id = ?1 AND disabled_at_ms IS NULL",
                params![sess.user_id],
                |r| {
                    Ok(User {
                        id: r.get(0)?,
                        email: r.get(1)?,
                        display_name: r.get(2)?,
                        created_at_ms: r.get(3)?,
                        disabled_at_ms: r.get(4)?,
                    })
                },
            )
            .optional()
            .map_err(map_sqlite_err)?;

        Ok(user.map(|u| (sess, u)))
    }

    pub fn revoke_session(&self, raw_token: &str) -> Result<bool> {
        let token_hash = sha256_hex(raw_token.trim());
        let conn = lock_conn(&self.conn);
        let updated = conn
            .execute(
                "UPDATE sessions SET revoked_at_ms = ?1 WHERE token_hash = ?2 AND revoked_at_ms IS NULL",
                params![now_ms(), token_hash],
            )
            .map_err(map_sqlite_err)?;
        Ok(updated > 0)
    }

    // -------------------------------------------------------------------------
    // Projects
    // -------------------------------------------------------------------------

    /// Ensures a `"default"` project exists (creating one with a fresh ULID if absent)
    /// and returns it. Used on startup so local dev and unauthenticated traffic have a
    /// real ULID-backed project database `<data_dir>/projects/<ulid>.duckdb`.
    pub fn ensure_default_project(&self) -> Result<Project> {
        if let Some(existing) = self.get_project_by_slug("default")? {
            return Ok(existing);
        }
        let id = new_ulid();
        let created_at_ms = now_ms();
        let conn = lock_conn(&self.conn);
        conn.execute(
            "INSERT OR IGNORE INTO projects (id, slug, name, owner_user_id, created_at_ms, deleted_at_ms)
             VALUES (?1, 'default', 'Default Project', ?2, ?3, NULL)",
            params![id, SYSTEM_OWNER_ULID, created_at_ms],
        )
        .map_err(map_sqlite_err)?;
        drop(conn);
        self.get_project_by_slug("default")?
            .ok_or_else(|| ControlPlaneError::Storage(anyhow::anyhow!("failed to bootstrap default project")))
    }

    pub fn create_project(
        &self,
        name: &str,
        slug: Option<&str>,
        owner_user_id: Option<&str>,
    ) -> Result<Project> {
        let name = name.trim().to_string();
        if name.is_empty() || name.len() > 120 {
            return Err(ControlPlaneError::InvalidArgument(
                "project name must be 1..=120 characters".into(),
            ));
        }
        let slug = match slug.map(str::trim).filter(|s| !s.is_empty()) {
            Some(s) => s.to_ascii_lowercase(),
            None => slugify(&name),
        };
        if !is_valid_slug(&slug) {
            return Err(ControlPlaneError::InvalidArgument(format!(
                "invalid project slug '{slug}' (use lowercase letters, digits, '-' or '_')"
            )));
        }
        let owner_id = match owner_user_id {
            Some(raw) => normalize_ulid(raw)?,
            None => SYSTEM_OWNER_ULID.to_string(),
        };

        let id = new_ulid();
        let created_at_ms = now_ms();
        let mut conn = lock_conn(&self.conn);
        let tx = conn.transaction().map_err(map_sqlite_err)?;
        tx.execute(
            "INSERT INTO projects (id, slug, name, owner_user_id, created_at_ms, deleted_at_ms)
             VALUES (?1, ?2, ?3, ?4, ?5, NULL)",
            params![id, slug, name, owner_id, created_at_ms],
        )
        .map_err(map_sqlite_err)?;

        if owner_id != SYSTEM_OWNER_ULID {
            let member_id = new_ulid();
            tx.execute(
                "INSERT INTO project_members (id, project_id, user_id, role, created_at_ms)
                 VALUES (?1, ?2, ?3, 'owner', ?4)",
                params![member_id, id, owner_id, created_at_ms],
            )
            .map_err(map_sqlite_err)?;
        }
        tx.commit().map_err(map_sqlite_err)?;

        Ok(Project {
            id,
            slug,
            name,
            owner_user_id: owner_id,
            created_at_ms,
            deleted_at_ms: None,
        })
    }

    pub fn get_project(&self, project_id: &str) -> Result<Option<Project>> {
        let project_id = normalize_ulid(project_id)?;
        let conn = lock_conn(&self.conn);
        conn.query_row(
            "SELECT id, slug, name, owner_user_id, created_at_ms, deleted_at_ms
             FROM projects
             WHERE id = ?1 AND deleted_at_ms IS NULL",
            params![project_id],
            |r| {
                Ok(Project {
                    id: r.get(0)?,
                    slug: r.get(1)?,
                    name: r.get(2)?,
                    owner_user_id: r.get(3)?,
                    created_at_ms: r.get(4)?,
                    deleted_at_ms: r.get(5)?,
                })
            },
        )
        .optional()
        .map_err(map_sqlite_err)
    }

    pub fn get_project_by_slug(&self, slug: &str) -> Result<Option<Project>> {
        let slug = slug.trim().to_ascii_lowercase();
        let conn = lock_conn(&self.conn);
        conn.query_row(
            "SELECT id, slug, name, owner_user_id, created_at_ms, deleted_at_ms
             FROM projects
             WHERE slug = ?1 AND deleted_at_ms IS NULL",
            params![slug],
            |r| {
                Ok(Project {
                    id: r.get(0)?,
                    slug: r.get(1)?,
                    name: r.get(2)?,
                    owner_user_id: r.get(3)?,
                    created_at_ms: r.get(4)?,
                    deleted_at_ms: r.get(5)?,
                })
            },
        )
        .optional()
        .map_err(map_sqlite_err)
    }

    pub fn list_all_projects(&self) -> Result<Vec<Project>> {
        let conn = lock_conn(&self.conn);
        let mut stmt = conn
            .prepare(
                "SELECT id, slug, name, owner_user_id, created_at_ms, deleted_at_ms
                 FROM projects
                 WHERE deleted_at_ms IS NULL
                 ORDER BY created_at_ms ASC, id ASC",
            )
            .map_err(map_sqlite_err)?;
        let rows = stmt
            .query_map([], |r| {
                Ok(Project {
                    id: r.get(0)?,
                    slug: r.get(1)?,
                    name: r.get(2)?,
                    owner_user_id: r.get(3)?,
                    created_at_ms: r.get(4)?,
                    deleted_at_ms: r.get(5)?,
                })
            })
            .map_err(map_sqlite_err)?;
        rows.collect::<std::result::Result<Vec<_>, _>>()
            .map_err(map_sqlite_err)
    }

    pub fn list_projects_for_user(&self, user_id: &str) -> Result<Vec<Project>> {
        let user_id = normalize_ulid(user_id)?;
        let conn = lock_conn(&self.conn);
        let mut stmt = conn
            .prepare(
                "SELECT DISTINCT p.id, p.slug, p.name, p.owner_user_id, p.created_at_ms, p.deleted_at_ms
                 FROM projects p
                 LEFT JOIN project_members pm ON pm.project_id = p.id
                 WHERE p.deleted_at_ms IS NULL
                   AND (p.owner_user_id = ?1 OR pm.user_id = ?1)
                 ORDER BY p.created_at_ms ASC, p.id ASC",
            )
            .map_err(map_sqlite_err)?;
        let rows = stmt
            .query_map(params![user_id], |r| {
                Ok(Project {
                    id: r.get(0)?,
                    slug: r.get(1)?,
                    name: r.get(2)?,
                    owner_user_id: r.get(3)?,
                    created_at_ms: r.get(4)?,
                    deleted_at_ms: r.get(5)?,
                })
            })
            .map_err(map_sqlite_err)?;
        rows.collect::<std::result::Result<Vec<_>, _>>()
            .map_err(map_sqlite_err)
    }

    pub fn update_project(&self, project_id: &str, name: &str) -> Result<Project> {
        let project_id = normalize_ulid(project_id)?;
        let name = name.trim().to_string();
        if name.is_empty() || name.len() > 120 {
            return Err(ControlPlaneError::InvalidArgument(
                "project name must be 1..=120 characters".into(),
            ));
        }
        let conn = lock_conn(&self.conn);
        let updated = conn
            .execute(
                "UPDATE projects SET name = ?1 WHERE id = ?2 AND deleted_at_ms IS NULL",
                params![name, project_id],
            )
            .map_err(map_sqlite_err)?;
        if updated == 0 {
            return Err(ControlPlaneError::NotFound(format!(
                "project {project_id}"
            )));
        }
        drop(conn);
        self.get_project(&project_id)?
            .ok_or_else(|| ControlPlaneError::NotFound(format!("project {project_id}")))
    }

    pub fn delete_project(&self, project_id: &str) -> Result<bool> {
        let project_id = normalize_ulid(project_id)?;
        let now = now_ms();
        let mut conn = lock_conn(&self.conn);
        let tx = conn.transaction().map_err(map_sqlite_err)?;
        let updated = tx
            .execute(
                "UPDATE projects SET deleted_at_ms = ?1 WHERE id = ?2 AND deleted_at_ms IS NULL",
                params![now, project_id],
            )
            .map_err(map_sqlite_err)?;
        if updated > 0 {
            tx.execute(
                "UPDATE project_api_keys SET revoked_at_ms = ?1 WHERE project_id = ?2 AND revoked_at_ms IS NULL",
                params![now, project_id],
            )
            .map_err(map_sqlite_err)?;
        }
        tx.commit().map_err(map_sqlite_err)?;
        drop(conn);
        self.invalidate_project_cache(&project_id);
        Ok(updated > 0)
    }

    // -------------------------------------------------------------------------
    // Project Members
    // -------------------------------------------------------------------------

    pub fn add_member(
        &self,
        project_id: &str,
        user_id: &str,
        role: MemberRole,
    ) -> Result<ProjectMember> {
        let project_id = normalize_ulid(project_id)?;
        let user_id = normalize_ulid(user_id)?;
        let id = new_ulid();
        let created_at_ms = now_ms();

        let conn = lock_conn(&self.conn);
        let project_exists: Option<i64> = conn
            .query_row(
                "SELECT 1 FROM projects WHERE id = ?1 AND deleted_at_ms IS NULL",
                params![project_id],
                |r| r.get(0),
            )
            .optional()
            .map_err(map_sqlite_err)?;
        if project_exists.is_none() {
            return Err(ControlPlaneError::NotFound(format!(
                "project {project_id}"
            )));
        }
        let user: Option<(String, String)> = conn
            .query_row(
                "SELECT email, display_name FROM users WHERE id = ?1 AND disabled_at_ms IS NULL",
                params![user_id],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )
            .optional()
            .map_err(map_sqlite_err)?;
        let Some((email, display_name)) = user else {
            return Err(ControlPlaneError::NotFound(format!("user {user_id}")));
        };

        conn.execute(
            "INSERT INTO project_members (id, project_id, user_id, role, created_at_ms)
             VALUES (?1, ?2, ?3, ?4, ?5)
             ON CONFLICT (project_id, user_id) DO UPDATE SET role = excluded.role",
            params![id, project_id, user_id, role.as_str(), created_at_ms],
        )
        .map_err(map_sqlite_err)?;

        let saved_id: String = conn
            .query_row(
                "SELECT id FROM project_members WHERE project_id = ?1 AND user_id = ?2",
                params![project_id, user_id],
                |r| r.get(0),
            )
            .map_err(map_sqlite_err)?;

        Ok(ProjectMember {
            id: saved_id,
            project_id,
            user_id,
            email: Some(email),
            display_name: Some(display_name),
            role,
            created_at_ms,
        })
    }

    pub fn remove_member(&self, project_id: &str, user_id: &str) -> Result<bool> {
        let project_id = normalize_ulid(project_id)?;
        let user_id = normalize_ulid(user_id)?;
        let conn = lock_conn(&self.conn);
        let deleted = conn
            .execute(
                "DELETE FROM project_members WHERE project_id = ?1 AND user_id = ?2",
                params![project_id, user_id],
            )
            .map_err(map_sqlite_err)?;
        Ok(deleted > 0)
    }

    pub fn list_members(&self, project_id: &str) -> Result<Vec<ProjectMember>> {
        let project_id = normalize_ulid(project_id)?;
        let conn = lock_conn(&self.conn);
        let mut stmt = conn
            .prepare(
                "SELECT pm.id, pm.project_id, pm.user_id, u.email, u.display_name, pm.role, pm.created_at_ms
                 FROM project_members pm
                 LEFT JOIN users u ON u.id = pm.user_id
                 WHERE pm.project_id = ?1
                 ORDER BY pm.created_at_ms ASC, pm.id ASC",
            )
            .map_err(map_sqlite_err)?;
        let rows = stmt
            .query_map(params![project_id], |r| {
                Ok((
                    r.get::<_, String>(0)?,
                    r.get::<_, String>(1)?,
                    r.get::<_, String>(2)?,
                    r.get::<_, Option<String>>(3)?,
                    r.get::<_, Option<String>>(4)?,
                    r.get::<_, String>(5)?,
                    r.get::<_, i64>(6)?,
                ))
            })
            .map_err(map_sqlite_err)?;

        let mut members = Vec::new();
        for row in rows {
            let (id, project_id, user_id, email, display_name, role_raw, created_at_ms) =
                row.map_err(map_sqlite_err)?;
            members.push(ProjectMember {
                id,
                project_id,
                user_id,
                email,
                display_name,
                role: MemberRole::parse(&role_raw)?,
                created_at_ms,
            });
        }
        Ok(members)
    }

    pub fn check_membership(&self, project_id: &str, user_id: &str) -> Result<Option<MemberRole>> {
        let project_id = normalize_ulid(project_id)?;
        let user_id = normalize_ulid(user_id)?;
        let conn = lock_conn(&self.conn);

        let project_owner: Option<String> = conn
            .query_row(
                "SELECT owner_user_id FROM projects WHERE id = ?1 AND deleted_at_ms IS NULL",
                params![project_id],
                |r| r.get(0),
            )
            .optional()
            .map_err(map_sqlite_err)?;
        let Some(owner) = project_owner else {
            return Ok(None);
        };
        if owner == user_id {
            return Ok(Some(MemberRole::Owner));
        }

        let role: Option<String> = conn
            .query_row(
                "SELECT role FROM project_members WHERE project_id = ?1 AND user_id = ?2",
                params![project_id, user_id],
                |r| r.get(0),
            )
            .optional()
            .map_err(map_sqlite_err)?;

        role.map(|r| MemberRole::parse(&r)).transpose()
    }

    // -------------------------------------------------------------------------
    // Project API Keys
    // -------------------------------------------------------------------------

    pub fn create_api_key(
        &self,
        project_id: &str,
        name: &str,
        scopes: &[ApiKeyScope],
    ) -> Result<CreatedApiKey> {
        let project_id = normalize_ulid(project_id)?;
        let name = name.trim().to_string();
        if name.is_empty() || name.len() > 120 {
            return Err(ControlPlaneError::InvalidArgument(
                "api key name must be 1..=120 characters".into(),
            ));
        }
        let scopes_str = format_scopes(scopes)?;
        let parsed_scopes = parse_scopes(&scopes_str)?;

        let conn = lock_conn(&self.conn);
        let project_exists: Option<i64> = conn
            .query_row(
                "SELECT 1 FROM projects WHERE id = ?1 AND deleted_at_ms IS NULL",
                params![project_id],
                |r| r.get(0),
            )
            .optional()
            .map_err(map_sqlite_err)?;
        if project_exists.is_none() {
            return Err(ControlPlaneError::NotFound(format!(
                "project {project_id}"
            )));
        }

        let id = new_ulid();
        let (key_prefix, raw_key) = generate_api_key();
        let key_hash = sha256_hex(&raw_key);
        let created_at_ms = now_ms();

        conn.execute(
            "INSERT INTO project_api_keys
                (id, project_id, name, key_prefix, key_hash, scopes, revoked_at_ms, last_used_at_ms, created_at_ms)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, NULL, NULL, ?7)",
            params![id, project_id, name, key_prefix, key_hash, scopes_str, created_at_ms],
        )
        .map_err(map_sqlite_err)?;

        Ok(CreatedApiKey {
            key: ProjectApiKey {
                id,
                project_id,
                name,
                key_prefix,
                scopes: parsed_scopes,
                revoked_at_ms: None,
                last_used_at_ms: None,
                created_at_ms,
            },
            raw_key,
        })
    }

    pub fn list_api_keys(&self, project_id: &str) -> Result<Vec<ProjectApiKey>> {
        let project_id = normalize_ulid(project_id)?;
        let conn = lock_conn(&self.conn);
        let mut stmt = conn
            .prepare(
                "SELECT id, project_id, name, key_prefix, scopes, revoked_at_ms, last_used_at_ms, created_at_ms
                 FROM project_api_keys
                 WHERE project_id = ?1
                 ORDER BY created_at_ms DESC, id DESC",
            )
            .map_err(map_sqlite_err)?;
        let rows = stmt
            .query_map(params![project_id], |r| {
                Ok((
                    r.get::<_, String>(0)?,
                    r.get::<_, String>(1)?,
                    r.get::<_, String>(2)?,
                    r.get::<_, String>(3)?,
                    r.get::<_, String>(4)?,
                    r.get::<_, Option<i64>>(5)?,
                    r.get::<_, Option<i64>>(6)?,
                    r.get::<_, i64>(7)?,
                ))
            })
            .map_err(map_sqlite_err)?;

        let mut keys = Vec::new();
        for row in rows {
            let (
                id,
                project_id,
                name,
                key_prefix,
                scopes_raw,
                revoked_at_ms,
                last_used_at_ms,
                created_at_ms,
            ) = row.map_err(map_sqlite_err)?;
            keys.push(ProjectApiKey {
                id,
                project_id,
                name,
                key_prefix,
                scopes: parse_scopes(&scopes_raw)?,
                revoked_at_ms,
                last_used_at_ms,
                created_at_ms,
            });
        }
        Ok(keys)
    }

    pub fn revoke_api_key(&self, project_id: &str, key_id: &str) -> Result<bool> {
        let project_id = normalize_ulid(project_id)?;
        let key_id = normalize_ulid(key_id)?;
        let conn = lock_conn(&self.conn);
        let key_hash: Option<String> = conn
            .query_row(
                "SELECT key_hash FROM project_api_keys WHERE id = ?1 AND project_id = ?2",
                params![key_id, project_id],
                |r| r.get(0),
            )
            .optional()
            .map_err(map_sqlite_err)?;
        let updated = conn
            .execute(
                "UPDATE project_api_keys
                 SET revoked_at_ms = ?1
                 WHERE id = ?2 AND project_id = ?3 AND revoked_at_ms IS NULL",
                params![now_ms(), key_id, project_id],
            )
            .map_err(map_sqlite_err)?;
        drop(conn);
        if let Some(hash) = key_hash
            && let Ok(mut cache) = self.api_key_cache.write()
        {
            cache.remove(&hash);
        }
        Ok(updated > 0)
    }

    /// Resolves a raw project API key (`om_live_...`) into its authoritative `project_id` ULID
    /// and scopes. Uses an in-memory TTL cache so high-RPS OTLP ingest avoids SQLite lookups.
    pub fn verify_api_key(&self, raw_key: &str) -> Result<Option<VerifiedApiKey>> {
        let trimmed = raw_key.trim();
        if !trimmed.starts_with("om_live_") {
            return Ok(None);
        }
        let key_hash = sha256_hex(trimmed);
        let now = Instant::now();

        if !self.cache_ttl.is_zero()
            && let Ok(cache) = self.api_key_cache.read()
            && let Some(entry) = cache.get(&key_hash)
            && entry.expires_at > now
        {
            return Ok(Some(entry.verified.clone()));
        }

        let conn = lock_conn(&self.conn);
        struct VerifyRow {
            key_id: String,
            project_id: String,
            scopes_raw: String,
            revoked_at_ms: Option<i64>,
            deleted_at_ms: Option<i64>,
        }
        let row = conn
            .query_row(
                "SELECT k.id, k.project_id, k.scopes, k.revoked_at_ms, p.deleted_at_ms
                 FROM project_api_keys k
                 JOIN projects p ON p.id = k.project_id
                 WHERE k.key_hash = ?1",
                params![key_hash],
                |r| {
                    Ok(VerifyRow {
                        key_id: r.get(0)?,
                        project_id: r.get(1)?,
                        scopes_raw: r.get(2)?,
                        revoked_at_ms: r.get(3)?,
                        deleted_at_ms: r.get(4)?,
                    })
                },
            )
            .optional()
            .map_err(map_sqlite_err)?;

        let Some(VerifyRow {
            key_id,
            project_id,
            scopes_raw,
            revoked_at_ms,
            deleted_at_ms,
        }) = row
        else {
            return Ok(None);
        };
        if revoked_at_ms.is_some() || deleted_at_ms.is_some() {
            return Ok(None);
        }

        let _ = conn.execute(
            "UPDATE project_api_keys SET last_used_at_ms = ?1 WHERE id = ?2",
            params![now_ms(), key_id],
        );
        drop(conn);

        let verified = VerifiedApiKey {
            key_id,
            project_id,
            scopes: parse_scopes(&scopes_raw)?,
        };
        if !self.cache_ttl.is_zero()
            && let Ok(mut cache) = self.api_key_cache.write()
        {
            if cache.len() >= 10_000 {
                cache.retain(|_, v| v.expires_at > now);
            }
            cache.insert(
                key_hash,
                CachedApiKey {
                    verified: verified.clone(),
                    expires_at: now + self.cache_ttl,
                },
            );
        }
        Ok(Some(verified))
    }

    fn invalidate_project_cache(&self, project_id: &str) {
        if let Ok(mut cache) = self.api_key_cache.write() {
            cache.retain(|_, v| v.verified.project_id != project_id);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::model::{is_valid_ulid, project_db_path};

    #[test]
    fn user_auth_and_sessions_use_ulids_and_argon2id() {
        let store = ControlPlaneStore::in_memory().unwrap();
        let user = store
            .register_user("Alice@Example.com ", "correct-horse-battery", "Alice")
            .unwrap();
        assert!(is_valid_ulid(&user.id));
        assert_eq!(user.email, "alice@example.com");

        let authed = store
            .authenticate_user("alice@example.com", "correct-horse-battery")
            .unwrap();
        assert_eq!(authed.id, user.id);
        assert!(store.authenticate_user("alice@example.com", "wrong-password").is_err());

        let (sess, token) = store.create_session(&user.id, None).unwrap();
        assert!(is_valid_ulid(&sess.id));
        assert!(token.starts_with("om_sess_"));

        let (verified_sess, verified_user) = store.verify_session(&token).unwrap().unwrap();
        assert_eq!(verified_sess.id, sess.id);
        assert_eq!(verified_user.id, user.id);

        assert!(store.revoke_session(&token).unwrap());
        assert!(store.verify_session(&token).unwrap().is_none());
    }

    #[test]
    fn projects_members_and_api_keys_isolate_by_ulid_without_foreign_keys() {
        let store = ControlPlaneStore::in_memory().unwrap();
        let alice = store
            .register_user("alice@overmind.ai", "supersecret123", "Alice")
            .unwrap();
        let bob = store
            .register_user("bob@overmind.ai", "supersecret456", "Bob")
            .unwrap();

        let proj_a = store
            .create_project("Support Copilot", None, Some(&alice.id))
            .unwrap();
        let proj_b = store
            .create_project("Code Agent", Some("code-agent"), Some(&bob.id))
            .unwrap();
        assert!(is_valid_ulid(&proj_a.id));
        assert_eq!(proj_a.slug, "support-copilot");
        assert_ne!(proj_a.id, proj_b.id);

        // Verify distinct per-project DuckDB paths
        let db_a = project_db_path("/data", &proj_a.id).unwrap();
        let db_b = project_db_path("/data", &proj_b.id).unwrap();
        assert_ne!(db_a, db_b);
        assert!(db_a.ends_with(format!("projects/{}.duckdb", proj_a.id)));
        assert!(project_db_path("/data", "../escape").is_err());

        // Memberships
        assert_eq!(
            store.check_membership(&proj_a.id, &alice.id).unwrap(),
            Some(MemberRole::Owner)
        );
        assert_eq!(store.check_membership(&proj_a.id, &bob.id).unwrap(), None);
        store
            .add_member(&proj_a.id, &bob.id, MemberRole::Member)
            .unwrap();
        assert_eq!(
            store.check_membership(&proj_a.id, &bob.id).unwrap(),
            Some(MemberRole::Member)
        );
        assert_eq!(store.list_members(&proj_a.id).unwrap().len(), 2);

        // API keys + cache invalidation on revoke & project delete
        let created_a = store
            .create_api_key(
                &proj_a.id,
                "prod ingest",
                &[ApiKeyScope::Ingest, ApiKeyScope::Read],
            )
            .unwrap();
        assert!(created_a.raw_key.starts_with(&created_a.key.key_prefix));
        let verified = store.verify_api_key(&created_a.raw_key).unwrap().unwrap();
        assert_eq!(verified.project_id, proj_a.id);
        assert!(verified.has_scope(ApiKeyScope::Ingest));
        assert!(!verified.has_scope(ApiKeyScope::Admin));

        // Revoking clears cache immediately
        assert!(store.revoke_api_key(&proj_a.id, &created_a.key.id).unwrap());
        assert!(store.verify_api_key(&created_a.raw_key).unwrap().is_none());

        // Deleting a project revokes its remaining keys and hides it from listings
        let created_b = store
            .create_api_key(&proj_b.id, "key b", &[ApiKeyScope::Ingest])
            .unwrap();
        assert!(store.verify_api_key(&created_b.raw_key).unwrap().is_some());
        assert!(store.delete_project(&proj_b.id).unwrap());
        assert!(store.verify_api_key(&created_b.raw_key).unwrap().is_none());
        assert!(store.get_project(&proj_b.id).unwrap().is_none());
    }

    #[test]
    fn sqlite_schema_contains_zero_foreign_keys() {
        let store = ControlPlaneStore::in_memory().unwrap();
        let conn = lock_conn(&store.conn);
        let mut stmt = conn
            .prepare("SELECT name, sql FROM sqlite_master WHERE type = 'table'")
            .unwrap();
        let tables: Vec<(String, String)> = stmt
            .query_map([], |r| Ok((r.get(0)?, r.get(1)?)))
            .unwrap()
            .collect::<std::result::Result<_, _>>()
            .unwrap();
        assert!(tables.len() >= 5);
        for (name, sql) in tables {
            assert!(
                !sql.to_ascii_uppercase().contains("FOREIGN KEY")
                    && !sql.to_ascii_uppercase().contains("REFERENCES"),
                "table {name} must not define foreign keys: {sql}"
            );
        }
    }

    #[test]
    fn superuser_owns_every_project_and_links_an_existing_email() {
        let store = ControlPlaneStore::in_memory().unwrap();
        let alice = store
            .register_user("alice@overmind.ai", "supersecret123", "Alice")
            .unwrap();
        let first = store
            .create_project("One", Some("one"), Some(&alice.id))
            .unwrap();
        let second = store
            .create_project("Two", Some("two"), Some(&alice.id))
            .unwrap();

        let superuser = store.ensure_superuser("Root@Overmind.ai").unwrap();
        assert_eq!(superuser.email, "root@overmind.ai");
        assert_eq!(
            store.check_membership(&first.id, &superuser.id).unwrap(),
            Some(MemberRole::Owner)
        );
        assert_eq!(
            store.check_membership(&second.id, &superuser.id).unwrap(),
            Some(MemberRole::Owner)
        );

        store.link_clerk_user(&superuser.id, "user_clerk_1").unwrap();
        let linked = store
            .get_user_by_clerk_id("user_clerk_1")
            .unwrap()
            .expect("linked");
        assert_eq!(linked.id, superuser.id);
    }
}
