package controlplane

import (
	"database/sql"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"

	"modernc.org/sqlite"
	sqlite3 "modernc.org/sqlite/lib"
)

// Pure ULID schema with ZERO foreign keys (referential checks live in Store).
// Kept byte-for-byte identical to packages/controlplane/src/store.rs.
const schemaSQL = `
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
`

const (
	DefaultSessionTTL     = 30 * 24 * time.Hour
	minSessionTTLMs       = int64(60_000)
	DefaultAPIKeyCacheTTL = 30 * time.Second
	SystemOwnerULID       = "00000000000000000000000000"
	maxAPIKeyCacheEntries = 10_000
)

type cachedAPIKey struct {
	verified  VerifiedAPIKey
	expiresAt time.Time
}

type Store struct {
	db          *sql.DB
	cacheMu     sync.RWMutex
	apiKeyCache map[string]cachedAPIKey
	cacheTTL    time.Duration
	cacheGen    uint64
}

func Open(path string) (*Store, error) {
	dir := filepath.Dir(path)
	if dir != "" && dir != "." {
		if err := os.MkdirAll(dir, 0o755); err != nil {
			return nil, fmt.Errorf("%w: creating controlplane directory %q: %v", ErrStorage, dir, err)
		}
	}
	db, err := sql.Open("sqlite", path)
	if err != nil {
		return nil, fmt.Errorf("%w: opening controlplane sqlite at %q: %v", ErrStorage, path, err)
	}
	return initStore(db)
}

func OpenInMemory() (*Store, error) {
	db, err := sql.Open("sqlite", ":memory:")
	if err != nil {
		return nil, fmt.Errorf("%w: opening in-memory controlplane sqlite: %v", ErrStorage, err)
	}
	return initStore(db)
}

func initStore(db *sql.DB) (*Store, error) {
	// Pin to one SQLite connection so connection-scoped pragmas persist and
	// in-memory databases never fork across pooled connections.
	db.SetMaxOpenConns(1)

	const pragmas = `
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA busy_timeout = 5000;
PRAGMA foreign_keys = OFF;
`
	if _, err := db.Exec(pragmas); err != nil {
		_ = db.Close()
		return nil, fmt.Errorf("%w: configuring controlplane sqlite pragmas: %v", ErrStorage, err)
	}
	if _, err := db.Exec(schemaSQL); err != nil {
		_ = db.Close()
		return nil, fmt.Errorf("%w: creating controlplane schema: %v", ErrStorage, err)
	}
	return &Store{
		db:          db,
		apiKeyCache: make(map[string]cachedAPIKey),
		cacheTTL:    DefaultAPIKeyCacheTTL,
	}, nil
}

func (s *Store) Close() error {
	if s == nil || s.db == nil {
		return nil
	}
	return s.db.Close()
}

func (s *Store) WithAPIKeyCacheTTL(ttl time.Duration) *Store {
	s.cacheMu.Lock()
	s.cacheTTL = ttl
	s.cacheMu.Unlock()
	return s
}

func nowMs() int64 {
	return time.Now().UTC().UnixMilli()
}

func normalizeEmail(raw string) (string, error) {
	email := strings.ToLower(strings.TrimSpace(raw))
	if email == "" || !strings.Contains(email, "@") || len(email) > 254 {
		return "", fmt.Errorf("%w: invalid email address: %s", ErrInvalidArgument, raw)
	}
	return email, nil
}

func formatScopes(scopes []APIKeyScope) (string, []APIKeyScope, error) {
	if len(scopes) == 0 {
		return "", nil, fmt.Errorf("%w: api key must have at least one scope", ErrInvalidArgument)
	}
	seen := make(map[APIKeyScope]struct{}, len(scopes))
	unique := make([]APIKeyScope, 0, len(scopes))
	parts := make([]string, 0, len(scopes))
	for _, raw := range scopes {
		parsed, err := ParseAPIKeyScope(string(raw))
		if err != nil {
			return "", nil, err
		}
		if _, ok := seen[parsed]; ok {
			continue
		}
		seen[parsed] = struct{}{}
		unique = append(unique, parsed)
		parts = append(parts, parsed.String())
	}
	return strings.Join(parts, ","), unique, nil
}

func parseScopes(raw string) ([]APIKeyScope, error) {
	parts := strings.Split(raw, ",")
	scopes := make([]APIKeyScope, 0, len(parts))
	for _, p := range parts {
		trimmed := strings.TrimSpace(p)
		if trimmed == "" {
			continue
		}
		scope, err := ParseAPIKeyScope(trimmed)
		if err != nil {
			return nil, err
		}
		scopes = append(scopes, scope)
	}
	return scopes, nil
}

func mapSQLiteErr(err error) error {
	if err == nil {
		return nil
	}
	var sqliteErr *sqlite.Error
	if errors.As(err, &sqliteErr) && (sqliteErr.Code()&0xFF) == sqlite3.SQLITE_CONSTRAINT {
		return fmt.Errorf("%w: %v", ErrConflict, err)
	}
	return fmt.Errorf("%w: %v", ErrStorage, err)
}

func nullInt64Ptr(v sql.NullInt64) *int64 {
	if !v.Valid {
		return nil
	}
	val := v.Int64
	return &val
}

func nullStringPtr(v sql.NullString) *string {
	if !v.Valid {
		return nil
	}
	val := v.String
	return &val
}

func cloneVerifiedAPIKey(v VerifiedAPIKey) VerifiedAPIKey {
	cp := v
	if v.Scopes != nil {
		cp.Scopes = make([]APIKeyScope, len(v.Scopes))
		copy(cp.Scopes, v.Scopes)
	}
	return cp
}

// -----------------------------------------------------------------------------
// Users & Authentication
// -----------------------------------------------------------------------------

func (s *Store) RegisterUser(email, password, displayName string) (*User, error) {
	normEmail, err := normalizeEmail(email)
	if err != nil {
		return nil, err
	}
	display := strings.TrimSpace(displayName)
	if display == "" {
		local, _, _ := strings.Cut(normEmail, "@")
		if local == "" {
			display = "user"
		} else {
			display = local
		}
	}
	passwordHash, err := HashPassword(password)
	if err != nil {
		return nil, err
	}
	id := NewULID()
	createdAtMs := nowMs()

	_, err = s.db.Exec(
		`INSERT INTO users (id, email, password_hash, display_name, created_at_ms, disabled_at_ms)
		 VALUES (?, ?, ?, ?, ?, NULL)`,
		id, normEmail, passwordHash, display, createdAtMs,
	)
	if err != nil {
		return nil, mapSQLiteErr(err)
	}

	return &User{
		ID:           id,
		Email:        normEmail,
		DisplayName:  display,
		CreatedAtMs:  createdAtMs,
		DisabledAtMs: nil,
	}, nil
}

func (s *Store) AuthenticateUser(email, password string) (*User, error) {
	normEmail, err := normalizeEmail(email)
	if err != nil {
		return nil, err
	}
	var (
		u            User
		passwordHash string
		disabledAt   sql.NullInt64
	)
	err = s.db.QueryRow(
		`SELECT id, email, password_hash, display_name, created_at_ms, disabled_at_ms
		 FROM users
		 WHERE email = ?`,
		normEmail,
	).Scan(&u.ID, &u.Email, &passwordHash, &u.DisplayName, &u.CreatedAtMs, &disabledAt)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, fmt.Errorf("%w: invalid email or password", ErrUnauthorized)
	}
	if err != nil {
		return nil, mapSQLiteErr(err)
	}
	u.DisabledAtMs = nullInt64Ptr(disabledAt)
	if u.DisabledAtMs != nil {
		return nil, fmt.Errorf("%w: user account is disabled", ErrUnauthorized)
	}
	if !VerifyPassword(password, passwordHash) {
		return nil, fmt.Errorf("%w: invalid email or password", ErrUnauthorized)
	}
	return &u, nil
}

func (s *Store) GetUser(userID string) (*User, error) {
	normID, err := NormalizeULID(userID)
	if err != nil {
		return nil, err
	}
	var (
		u          User
		disabledAt sql.NullInt64
	)
	err = s.db.QueryRow(
		`SELECT id, email, display_name, created_at_ms, disabled_at_ms
		 FROM users
		 WHERE id = ?`,
		normID,
	).Scan(&u.ID, &u.Email, &u.DisplayName, &u.CreatedAtMs, &disabledAt)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, nil
	}
	if err != nil {
		return nil, mapSQLiteErr(err)
	}
	u.DisabledAtMs = nullInt64Ptr(disabledAt)
	return &u, nil
}

func (s *Store) GetUserByEmail(email string) (*User, error) {
	normEmail, err := normalizeEmail(email)
	if err != nil {
		return nil, err
	}
	var (
		u          User
		disabledAt sql.NullInt64
	)
	err = s.db.QueryRow(
		`SELECT id, email, display_name, created_at_ms, disabled_at_ms
		 FROM users
		 WHERE email = ?`,
		normEmail,
	).Scan(&u.ID, &u.Email, &u.DisplayName, &u.CreatedAtMs, &disabledAt)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, nil
	}
	if err != nil {
		return nil, mapSQLiteErr(err)
	}
	u.DisabledAtMs = nullInt64Ptr(disabledAt)
	return &u, nil
}

func (s *Store) CreateSession(userID string, ttl time.Duration) (*Session, string, error) {
	normUserID, err := NormalizeULID(userID)
	if err != nil {
		return nil, "", err
	}
	var exists int64
	err = s.db.QueryRow(
		`SELECT 1 FROM users WHERE id = ? AND disabled_at_ms IS NULL`,
		normUserID,
	).Scan(&exists)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, "", fmt.Errorf("%w: user %s", ErrNotFound, normUserID)
	}
	if err != nil {
		return nil, "", mapSQLiteErr(err)
	}

	rawToken, err := GenerateSessionToken()
	if err != nil {
		return nil, "", err
	}
	id := NewULID()
	tokenHash := SHA256Hex(rawToken)
	createdAtMs := nowMs()
	ttlMs := DefaultSessionTTL.Milliseconds()
	if ttl > 0 {
		ttlMs = ttl.Milliseconds()
		if ttlMs < minSessionTTLMs {
			ttlMs = minSessionTTLMs
		}
	}
	expiresAtMs := createdAtMs + ttlMs

	_, err = s.db.Exec(
		`INSERT INTO sessions (id, user_id, token_hash, expires_at_ms, revoked_at_ms, created_at_ms)
		 VALUES (?, ?, ?, ?, NULL, ?)`,
		id, normUserID, tokenHash, expiresAtMs, createdAtMs,
	)
	if err != nil {
		return nil, "", mapSQLiteErr(err)
	}

	return &Session{
		ID:          id,
		UserID:      normUserID,
		ExpiresAtMs: expiresAtMs,
		RevokedAtMs: nil,
		CreatedAtMs: createdAtMs,
	}, rawToken, nil
}

func (s *Store) VerifySession(rawToken string) (*Session, *User, error) {
	trimmed := strings.TrimSpace(rawToken)
	if trimmed == "" {
		return nil, nil, nil
	}
	tokenHash := SHA256Hex(trimmed)
	now := nowMs()

	var (
		sess      Session
		revokedAt sql.NullInt64
	)
	err := s.db.QueryRow(
		`SELECT id, user_id, expires_at_ms, revoked_at_ms, created_at_ms
		 FROM sessions
		 WHERE token_hash = ?`,
		tokenHash,
	).Scan(&sess.ID, &sess.UserID, &sess.ExpiresAtMs, &revokedAt, &sess.CreatedAtMs)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, nil, nil
	}
	if err != nil {
		return nil, nil, mapSQLiteErr(err)
	}
	sess.RevokedAtMs = nullInt64Ptr(revokedAt)
	if sess.RevokedAtMs != nil || sess.ExpiresAtMs <= now {
		return nil, nil, nil
	}

	var (
		u          User
		disabledAt sql.NullInt64
	)
	err = s.db.QueryRow(
		`SELECT id, email, display_name, created_at_ms, disabled_at_ms
		 FROM users
		 WHERE id = ? AND disabled_at_ms IS NULL`,
		sess.UserID,
	).Scan(&u.ID, &u.Email, &u.DisplayName, &u.CreatedAtMs, &disabledAt)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, nil, nil
	}
	if err != nil {
		return nil, nil, mapSQLiteErr(err)
	}
	u.DisabledAtMs = nullInt64Ptr(disabledAt)
	return &sess, &u, nil
}

func (s *Store) RevokeSession(rawToken string) (bool, error) {
	tokenHash := SHA256Hex(strings.TrimSpace(rawToken))
	res, err := s.db.Exec(
		`UPDATE sessions SET revoked_at_ms = ? WHERE token_hash = ? AND revoked_at_ms IS NULL`,
		nowMs(), tokenHash,
	)
	if err != nil {
		return false, mapSQLiteErr(err)
	}
	n, err := res.RowsAffected()
	if err != nil {
		return false, mapSQLiteErr(err)
	}
	return n > 0, nil
}

// -----------------------------------------------------------------------------
// Projects
// -----------------------------------------------------------------------------

func (s *Store) EnsureDefaultProject() (*Project, error) {
	existing, err := s.GetProjectBySlug("default")
	if err != nil {
		return nil, err
	}
	if existing != nil {
		return existing, nil
	}
	id := NewULID()
	createdAtMs := nowMs()
	_, err = s.db.Exec(
		`INSERT OR IGNORE INTO projects (id, slug, name, owner_user_id, created_at_ms, deleted_at_ms)
		 VALUES (?, 'default', 'Default Project', ?, ?, NULL)`,
		id, SystemOwnerULID, createdAtMs,
	)
	if err != nil {
		return nil, mapSQLiteErr(err)
	}
	proj, err := s.GetProjectBySlug("default")
	if err != nil {
		return nil, err
	}
	if proj == nil {
		return nil, fmt.Errorf("%w: failed to bootstrap default project", ErrStorage)
	}
	return proj, nil
}

func (s *Store) CreateProject(name, slug, ownerUserID string) (*Project, error) {
	cleanName := strings.TrimSpace(name)
	if len(cleanName) == 0 || len(cleanName) > 120 {
		return nil, fmt.Errorf("%w: project name must be 1..=120 characters", ErrInvalidArgument)
	}
	cleanSlug := strings.ToLower(strings.TrimSpace(slug))
	if cleanSlug == "" {
		cleanSlug = Slugify(cleanName)
	}
	if !IsValidSlug(cleanSlug) {
		return nil, fmt.Errorf("%w: invalid project slug '%s' (use lowercase letters, digits, '-' or '_')", ErrInvalidArgument, cleanSlug)
	}
	ownerID := SystemOwnerULID
	if strings.TrimSpace(ownerUserID) != "" {
		var err error
		ownerID, err = NormalizeULID(ownerUserID)
		if err != nil {
			return nil, err
		}
	}

	id := NewULID()
	createdAtMs := nowMs()

	tx, err := s.db.Begin()
	if err != nil {
		return nil, mapSQLiteErr(err)
	}
	defer func() { _ = tx.Rollback() }()

	_, err = tx.Exec(
		`INSERT INTO projects (id, slug, name, owner_user_id, created_at_ms, deleted_at_ms)
		 VALUES (?, ?, ?, ?, ?, NULL)`,
		id, cleanSlug, cleanName, ownerID, createdAtMs,
	)
	if err != nil {
		return nil, mapSQLiteErr(err)
	}
	if ownerID != SystemOwnerULID {
		memberID := NewULID()
		_, err = tx.Exec(
			`INSERT INTO project_members (id, project_id, user_id, role, created_at_ms)
			 VALUES (?, ?, ?, 'owner', ?)`,
			memberID, id, ownerID, createdAtMs,
		)
		if err != nil {
			return nil, mapSQLiteErr(err)
		}
	}
	if err := tx.Commit(); err != nil {
		return nil, mapSQLiteErr(err)
	}

	return &Project{
		ID:          id,
		Slug:        cleanSlug,
		Name:        cleanName,
		OwnerUserID: ownerID,
		CreatedAtMs: createdAtMs,
		DeletedAtMs: nil,
	}, nil
}

func (s *Store) GetProject(projectID string) (*Project, error) {
	normID, err := NormalizeULID(projectID)
	if err != nil {
		return nil, err
	}
	var (
		p         Project
		deletedAt sql.NullInt64
	)
	err = s.db.QueryRow(
		`SELECT id, slug, name, owner_user_id, created_at_ms, deleted_at_ms
		 FROM projects
		 WHERE id = ? AND deleted_at_ms IS NULL`,
		normID,
	).Scan(&p.ID, &p.Slug, &p.Name, &p.OwnerUserID, &p.CreatedAtMs, &deletedAt)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, nil
	}
	if err != nil {
		return nil, mapSQLiteErr(err)
	}
	p.DeletedAtMs = nullInt64Ptr(deletedAt)
	return &p, nil
}

func (s *Store) GetProjectBySlug(slug string) (*Project, error) {
	cleanSlug := strings.ToLower(strings.TrimSpace(slug))
	var (
		p         Project
		deletedAt sql.NullInt64
	)
	err := s.db.QueryRow(
		`SELECT id, slug, name, owner_user_id, created_at_ms, deleted_at_ms
		 FROM projects
		 WHERE slug = ? AND deleted_at_ms IS NULL`,
		cleanSlug,
	).Scan(&p.ID, &p.Slug, &p.Name, &p.OwnerUserID, &p.CreatedAtMs, &deletedAt)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, nil
	}
	if err != nil {
		return nil, mapSQLiteErr(err)
	}
	p.DeletedAtMs = nullInt64Ptr(deletedAt)
	return &p, nil
}

func (s *Store) ListAllProjects() ([]Project, error) {
	rows, err := s.db.Query(
		`SELECT id, slug, name, owner_user_id, created_at_ms, deleted_at_ms
		 FROM projects
		 WHERE deleted_at_ms IS NULL
		 ORDER BY created_at_ms ASC, id ASC`,
	)
	if err != nil {
		return nil, mapSQLiteErr(err)
	}
	defer rows.Close()
	return scanProjects(rows)
}

func (s *Store) ListProjectsForUser(userID string) ([]Project, error) {
	normUserID, err := NormalizeULID(userID)
	if err != nil {
		return nil, err
	}
	rows, err := s.db.Query(
		`SELECT DISTINCT p.id, p.slug, p.name, p.owner_user_id, p.created_at_ms, p.deleted_at_ms
		 FROM projects p
		 LEFT JOIN project_members pm ON pm.project_id = p.id
		 WHERE p.deleted_at_ms IS NULL
		   AND (p.owner_user_id = ? OR pm.user_id = ? OR p.owner_user_id = ?)
		 ORDER BY p.created_at_ms ASC, p.id ASC`,
		normUserID, normUserID, SystemOwnerULID,
	)
	if err != nil {
		return nil, mapSQLiteErr(err)
	}
	defer rows.Close()
	return scanProjects(rows)
}

func scanProjects(rows *sql.Rows) ([]Project, error) {
	projects := make([]Project, 0)
	for rows.Next() {
		var (
			p         Project
			deletedAt sql.NullInt64
		)
		if err := rows.Scan(&p.ID, &p.Slug, &p.Name, &p.OwnerUserID, &p.CreatedAtMs, &deletedAt); err != nil {
			return nil, mapSQLiteErr(err)
		}
		p.DeletedAtMs = nullInt64Ptr(deletedAt)
		projects = append(projects, p)
	}
	if err := rows.Err(); err != nil {
		return nil, mapSQLiteErr(err)
	}
	return projects, nil
}

func (s *Store) UpdateProject(projectID, name string) (*Project, error) {
	normID, err := NormalizeULID(projectID)
	if err != nil {
		return nil, err
	}
	cleanName := strings.TrimSpace(name)
	if len(cleanName) == 0 || len(cleanName) > 120 {
		return nil, fmt.Errorf("%w: project name must be 1..=120 characters", ErrInvalidArgument)
	}
	res, err := s.db.Exec(
		`UPDATE projects SET name = ? WHERE id = ? AND deleted_at_ms IS NULL`,
		cleanName, normID,
	)
	if err != nil {
		return nil, mapSQLiteErr(err)
	}
	updated, err := res.RowsAffected()
	if err != nil {
		return nil, mapSQLiteErr(err)
	}
	if updated == 0 {
		return nil, fmt.Errorf("%w: project %s", ErrNotFound, normID)
	}
	proj, err := s.GetProject(normID)
	if err != nil {
		return nil, err
	}
	if proj == nil {
		return nil, fmt.Errorf("%w: project %s", ErrNotFound, normID)
	}
	return proj, nil
}

func (s *Store) DeleteProject(projectID string) (bool, error) {
	normID, err := NormalizeULID(projectID)
	if err != nil {
		return false, err
	}
	now := nowMs()
	tx, err := s.db.Begin()
	if err != nil {
		return false, mapSQLiteErr(err)
	}
	defer func() { _ = tx.Rollback() }()

	res, err := tx.Exec(
		`UPDATE projects SET deleted_at_ms = ? WHERE id = ? AND deleted_at_ms IS NULL`,
		now, normID,
	)
	if err != nil {
		return false, mapSQLiteErr(err)
	}
	updated, err := res.RowsAffected()
	if err != nil {
		return false, mapSQLiteErr(err)
	}
	if updated > 0 {
		if _, err := tx.Exec(
			`UPDATE project_api_keys SET revoked_at_ms = ? WHERE project_id = ? AND revoked_at_ms IS NULL`,
			now, normID,
		); err != nil {
			return false, mapSQLiteErr(err)
		}
	}
	if err := tx.Commit(); err != nil {
		return false, mapSQLiteErr(err)
	}
	s.invalidateProjectCache(normID)
	return updated > 0, nil
}

// -----------------------------------------------------------------------------
// Project Members
// -----------------------------------------------------------------------------

func (s *Store) AddMember(projectID, userID string, role MemberRole) (*ProjectMember, error) {
	normProjectID, err := NormalizeULID(projectID)
	if err != nil {
		return nil, err
	}
	normUserID, err := NormalizeULID(userID)
	if err != nil {
		return nil, err
	}
	parsedRole, err := ParseMemberRole(string(role))
	if err != nil {
		return nil, err
	}

	var exists int64
	err = s.db.QueryRow(
		`SELECT 1 FROM projects WHERE id = ? AND deleted_at_ms IS NULL`,
		normProjectID,
	).Scan(&exists)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, fmt.Errorf("%w: project %s", ErrNotFound, normProjectID)
	}
	if err != nil {
		return nil, mapSQLiteErr(err)
	}

	var email, displayName string
	err = s.db.QueryRow(
		`SELECT email, display_name FROM users WHERE id = ? AND disabled_at_ms IS NULL`,
		normUserID,
	).Scan(&email, &displayName)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, fmt.Errorf("%w: user %s", ErrNotFound, normUserID)
	}
	if err != nil {
		return nil, mapSQLiteErr(err)
	}

	id := NewULID()
	createdAtMs := nowMs()
	_, err = s.db.Exec(
		`INSERT INTO project_members (id, project_id, user_id, role, created_at_ms)
		 VALUES (?, ?, ?, ?, ?)
		 ON CONFLICT (project_id, user_id) DO UPDATE SET role = excluded.role`,
		id, normProjectID, normUserID, parsedRole.String(), createdAtMs,
	)
	if err != nil {
		return nil, mapSQLiteErr(err)
	}

	var savedID string
	err = s.db.QueryRow(
		`SELECT id FROM project_members WHERE project_id = ? AND user_id = ?`,
		normProjectID, normUserID,
	).Scan(&savedID)
	if err != nil {
		return nil, mapSQLiteErr(err)
	}

	return &ProjectMember{
		ID:          savedID,
		ProjectID:   normProjectID,
		UserID:      normUserID,
		Email:       &email,
		DisplayName: &displayName,
		Role:        parsedRole,
		CreatedAtMs: createdAtMs,
	}, nil
}

func (s *Store) RemoveMember(projectID, userID string) (bool, error) {
	normProjectID, err := NormalizeULID(projectID)
	if err != nil {
		return false, err
	}
	normUserID, err := NormalizeULID(userID)
	if err != nil {
		return false, err
	}
	res, err := s.db.Exec(
		`DELETE FROM project_members WHERE project_id = ? AND user_id = ?`,
		normProjectID, normUserID,
	)
	if err != nil {
		return false, mapSQLiteErr(err)
	}
	deleted, err := res.RowsAffected()
	if err != nil {
		return false, mapSQLiteErr(err)
	}
	return deleted > 0, nil
}

func (s *Store) ListMembers(projectID string) ([]ProjectMember, error) {
	normProjectID, err := NormalizeULID(projectID)
	if err != nil {
		return nil, err
	}
	rows, err := s.db.Query(
		`SELECT pm.id, pm.project_id, pm.user_id, u.email, u.display_name, pm.role, pm.created_at_ms
		 FROM project_members pm
		 LEFT JOIN users u ON u.id = pm.user_id
		 WHERE pm.project_id = ?
		 ORDER BY pm.created_at_ms ASC, pm.id ASC`,
		normProjectID,
	)
	if err != nil {
		return nil, mapSQLiteErr(err)
	}
	defer rows.Close()

	members := make([]ProjectMember, 0)
	for rows.Next() {
		var (
			m           ProjectMember
			email       sql.NullString
			displayName sql.NullString
			roleRaw     string
		)
		if err := rows.Scan(&m.ID, &m.ProjectID, &m.UserID, &email, &displayName, &roleRaw, &m.CreatedAtMs); err != nil {
			return nil, mapSQLiteErr(err)
		}
		role, err := ParseMemberRole(roleRaw)
		if err != nil {
			return nil, err
		}
		m.Email = nullStringPtr(email)
		m.DisplayName = nullStringPtr(displayName)
		m.Role = role
		members = append(members, m)
	}
	if err := rows.Err(); err != nil {
		return nil, mapSQLiteErr(err)
	}
	return members, nil
}

func (s *Store) CheckMembership(projectID, userID string) (MemberRole, bool, error) {
	normProjectID, err := NormalizeULID(projectID)
	if err != nil {
		return "", false, err
	}
	normUserID, err := NormalizeULID(userID)
	if err != nil {
		return "", false, err
	}

	var owner string
	err = s.db.QueryRow(
		`SELECT owner_user_id FROM projects WHERE id = ? AND deleted_at_ms IS NULL`,
		normProjectID,
	).Scan(&owner)
	if errors.Is(err, sql.ErrNoRows) {
		return "", false, nil
	}
	if err != nil {
		return "", false, mapSQLiteErr(err)
	}
	if owner == normUserID || owner == SystemOwnerULID {
		return RoleOwner, true, nil
	}

	var roleRaw string
	err = s.db.QueryRow(
		`SELECT role FROM project_members WHERE project_id = ? AND user_id = ?`,
		normProjectID, normUserID,
	).Scan(&roleRaw)
	if errors.Is(err, sql.ErrNoRows) {
		return "", false, nil
	}
	if err != nil {
		return "", false, mapSQLiteErr(err)
	}
	role, err := ParseMemberRole(roleRaw)
	if err != nil {
		return "", false, err
	}
	return role, true, nil
}

// -----------------------------------------------------------------------------
// Project API Keys
// -----------------------------------------------------------------------------

func (s *Store) CreateAPIKey(projectID, name string, scopes []APIKeyScope) (*CreatedAPIKey, error) {
	normProjectID, err := NormalizeULID(projectID)
	if err != nil {
		return nil, err
	}
	cleanName := strings.TrimSpace(name)
	if len(cleanName) == 0 || len(cleanName) > 120 {
		return nil, fmt.Errorf("%w: api key name must be 1..=120 characters", ErrInvalidArgument)
	}
	scopesStr, uniqueScopes, err := formatScopes(scopes)
	if err != nil {
		return nil, err
	}

	var exists int64
	err = s.db.QueryRow(
		`SELECT 1 FROM projects WHERE id = ? AND deleted_at_ms IS NULL`,
		normProjectID,
	).Scan(&exists)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, fmt.Errorf("%w: project %s", ErrNotFound, normProjectID)
	}
	if err != nil {
		return nil, mapSQLiteErr(err)
	}

	keyPrefix, rawKey, err := GenerateAPIKey()
	if err != nil {
		return nil, err
	}
	id := NewULID()
	keyHash := SHA256Hex(rawKey)
	createdAtMs := nowMs()

	_, err = s.db.Exec(
		`INSERT INTO project_api_keys
			(id, project_id, name, key_prefix, key_hash, scopes, revoked_at_ms, last_used_at_ms, created_at_ms)
		 VALUES (?, ?, ?, ?, ?, ?, NULL, NULL, ?)`,
		id, normProjectID, cleanName, keyPrefix, keyHash, scopesStr, createdAtMs,
	)
	if err != nil {
		return nil, mapSQLiteErr(err)
	}

	return &CreatedAPIKey{
		Key: ProjectAPIKey{
			ID:           id,
			ProjectID:    normProjectID,
			Name:         cleanName,
			KeyPrefix:    keyPrefix,
			Scopes:       uniqueScopes,
			RevokedAtMs:  nil,
			LastUsedAtMs: nil,
			CreatedAtMs:  createdAtMs,
		},
		RawKey: rawKey,
	}, nil
}

func (s *Store) ListAPIKeys(projectID string) ([]ProjectAPIKey, error) {
	normProjectID, err := NormalizeULID(projectID)
	if err != nil {
		return nil, err
	}
	rows, err := s.db.Query(
		`SELECT id, project_id, name, key_prefix, scopes, revoked_at_ms, last_used_at_ms, created_at_ms
		 FROM project_api_keys
		 WHERE project_id = ?
		 ORDER BY created_at_ms DESC, id DESC`,
		normProjectID,
	)
	if err != nil {
		return nil, mapSQLiteErr(err)
	}
	defer rows.Close()

	keys := make([]ProjectAPIKey, 0)
	for rows.Next() {
		var (
			k          ProjectAPIKey
			scopesRaw  string
			revokedAt  sql.NullInt64
			lastUsedAt sql.NullInt64
		)
		if err := rows.Scan(&k.ID, &k.ProjectID, &k.Name, &k.KeyPrefix, &scopesRaw, &revokedAt, &lastUsedAt, &k.CreatedAtMs); err != nil {
			return nil, mapSQLiteErr(err)
		}
		scopes, err := parseScopes(scopesRaw)
		if err != nil {
			return nil, err
		}
		k.Scopes = scopes
		k.RevokedAtMs = nullInt64Ptr(revokedAt)
		k.LastUsedAtMs = nullInt64Ptr(lastUsedAt)
		keys = append(keys, k)
	}
	if err := rows.Err(); err != nil {
		return nil, mapSQLiteErr(err)
	}
	return keys, nil
}

func (s *Store) RevokeAPIKey(projectID, keyID string) (bool, error) {
	normProjectID, err := NormalizeULID(projectID)
	if err != nil {
		return false, err
	}
	normKeyID, err := NormalizeULID(keyID)
	if err != nil {
		return false, err
	}

	var keyHash sql.NullString
	err = s.db.QueryRow(
		`SELECT key_hash FROM project_api_keys WHERE id = ? AND project_id = ?`,
		normKeyID, normProjectID,
	).Scan(&keyHash)
	if err != nil && !errors.Is(err, sql.ErrNoRows) {
		return false, mapSQLiteErr(err)
	}

	res, err := s.db.Exec(
		`UPDATE project_api_keys
		 SET revoked_at_ms = ?
		 WHERE id = ? AND project_id = ? AND revoked_at_ms IS NULL`,
		nowMs(), normKeyID, normProjectID,
	)
	if err != nil {
		return false, mapSQLiteErr(err)
	}
	updated, err := res.RowsAffected()
	if err != nil {
		return false, mapSQLiteErr(err)
	}

	if keyHash.Valid {
		s.cacheMu.Lock()
		delete(s.apiKeyCache, keyHash.String)
		s.cacheGen++
		s.cacheMu.Unlock()
	}
	return updated > 0, nil
}

// VerifyAPIKey resolves a raw project API key (om_live_...) into its authoritative
// project_id ULID and scopes, using a thread-safe TTL cache for zero-DB-hit hot paths.
func (s *Store) VerifyAPIKey(rawKey string) (*VerifiedAPIKey, error) {
	trimmed := strings.TrimSpace(rawKey)
	if !strings.HasPrefix(trimmed, "om_live_") {
		return nil, nil
	}
	keyHash := SHA256Hex(trimmed)
	now := time.Now()

	s.cacheMu.RLock()
	ttl := s.cacheTTL
	gen := s.cacheGen
	if ttl > 0 {
		if entry, ok := s.apiKeyCache[keyHash]; ok && entry.expiresAt.After(now) {
			cp := cloneVerifiedAPIKey(entry.verified)
			s.cacheMu.RUnlock()
			return &cp, nil
		}
	}
	s.cacheMu.RUnlock()

	var (
		keyID     string
		projectID string
		scopesRaw string
		revokedAt sql.NullInt64
		deletedAt sql.NullInt64
	)
	err := s.db.QueryRow(
		`SELECT k.id, k.project_id, k.scopes, k.revoked_at_ms, p.deleted_at_ms
		 FROM project_api_keys k
		 JOIN projects p ON p.id = k.project_id
		 WHERE k.key_hash = ?`,
		keyHash,
	).Scan(&keyID, &projectID, &scopesRaw, &revokedAt, &deletedAt)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, nil
	}
	if err != nil {
		return nil, mapSQLiteErr(err)
	}
	if revokedAt.Valid || deletedAt.Valid {
		return nil, nil
	}

	_, _ = s.db.Exec(
		`UPDATE project_api_keys SET last_used_at_ms = ? WHERE id = ?`,
		nowMs(), keyID,
	)

	scopes, err := parseScopes(scopesRaw)
	if err != nil {
		return nil, err
	}
	verified := VerifiedAPIKey{
		KeyID:     keyID,
		ProjectID: projectID,
		Scopes:    scopes,
	}

	if ttl > 0 {
		s.cacheMu.Lock()
		if s.cacheTTL > 0 && s.cacheGen == gen {
			if len(s.apiKeyCache) >= maxAPIKeyCacheEntries {
				for k, v := range s.apiKeyCache {
					if !v.expiresAt.After(now) {
						delete(s.apiKeyCache, k)
					}
				}
			}
			s.apiKeyCache[keyHash] = cachedAPIKey{
				verified:  cloneVerifiedAPIKey(verified),
				expiresAt: now.Add(s.cacheTTL),
			}
		}
		s.cacheMu.Unlock()
	}
	return &verified, nil
}

func (s *Store) invalidateProjectCache(projectID string) {
	s.cacheMu.Lock()
	for k, v := range s.apiKeyCache {
		if v.verified.ProjectID == projectID {
			delete(s.apiKeyCache, k)
		}
	}
	s.cacheGen++
	s.cacheMu.Unlock()
}
