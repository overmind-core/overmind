package controlplane

import (
	"crypto/rand"
	"errors"
	"fmt"
	"path/filepath"
	"strings"
	"time"

	"github.com/oklog/ulid/v2"
)

var (
	ErrInvalidArgument = errors.New("invalid argument")
	ErrUnauthorized    = errors.New("unauthorized")
	ErrForbidden       = errors.New("forbidden")
	ErrNotFound        = errors.New("not found")
	ErrConflict        = errors.New("conflict")
	ErrStorage         = errors.New("storage error")
)

type MemberRole string

const (
	RoleOwner  MemberRole = "owner"
	RoleAdmin  MemberRole = "admin"
	RoleMember MemberRole = "member"
	RoleViewer MemberRole = "viewer"
)

func (r MemberRole) String() string {
	return string(r)
}

func (r MemberRole) CanManage() bool {
	return r == RoleOwner || r == RoleAdmin
}

func ParseMemberRole(raw string) (MemberRole, error) {
	switch strings.ToLower(strings.TrimSpace(raw)) {
	case string(RoleOwner):
		return RoleOwner, nil
	case string(RoleAdmin):
		return RoleAdmin, nil
	case string(RoleMember):
		return RoleMember, nil
	case string(RoleViewer):
		return RoleViewer, nil
	default:
		return "", fmt.Errorf("%w: invalid member role: %s", ErrInvalidArgument, raw)
	}
}

type APIKeyScope string

const (
	ScopeIngest APIKeyScope = "ingest"
	ScopeRead   APIKeyScope = "read"
	ScopeAdmin  APIKeyScope = "admin"
)

func (s APIKeyScope) String() string {
	return string(s)
}

func ParseAPIKeyScope(raw string) (APIKeyScope, error) {
	switch strings.ToLower(strings.TrimSpace(raw)) {
	case string(ScopeIngest):
		return ScopeIngest, nil
	case string(ScopeRead):
		return ScopeRead, nil
	case string(ScopeAdmin):
		return ScopeAdmin, nil
	default:
		return "", fmt.Errorf("%w: invalid api key scope: %s", ErrInvalidArgument, raw)
	}
}

type User struct {
	ID           string `json:"id"`
	Email        string `json:"email"`
	DisplayName  string `json:"display_name"`
	CreatedAtMs  int64  `json:"created_at_ms"`
	DisabledAtMs *int64 `json:"disabled_at_ms"`
}

type Session struct {
	ID          string `json:"id"`
	UserID      string `json:"user_id"`
	ExpiresAtMs int64  `json:"expires_at_ms"`
	RevokedAtMs *int64 `json:"revoked_at_ms"`
	CreatedAtMs int64  `json:"created_at_ms"`
}

type Project struct {
	ID          string `json:"id"`
	Slug        string `json:"slug"`
	Name        string `json:"name"`
	OwnerUserID string `json:"owner_user_id"`
	CreatedAtMs int64  `json:"created_at_ms"`
	DeletedAtMs *int64 `json:"deleted_at_ms"`
}

type ProjectMember struct {
	ID          string     `json:"id"`
	ProjectID   string     `json:"project_id"`
	UserID      string     `json:"user_id"`
	Email       *string    `json:"email"`
	DisplayName *string    `json:"display_name"`
	Role        MemberRole `json:"role"`
	CreatedAtMs int64      `json:"created_at_ms"`
}

type ProjectAPIKey struct {
	ID           string        `json:"id"`
	ProjectID    string        `json:"project_id"`
	Name         string        `json:"name"`
	KeyPrefix    string        `json:"key_prefix"`
	Scopes       []APIKeyScope `json:"scopes"`
	RevokedAtMs  *int64        `json:"revoked_at_ms"`
	LastUsedAtMs *int64        `json:"last_used_at_ms"`
	CreatedAtMs  int64         `json:"created_at_ms"`
}

type CreatedAPIKey struct {
	Key    ProjectAPIKey `json:"key"`
	RawKey string        `json:"raw_key"`
}

type VerifiedAPIKey struct {
	KeyID     string        `json:"key_id"`
	ProjectID string        `json:"project_id"`
	Scopes    []APIKeyScope `json:"scopes"`
}

func (v VerifiedAPIKey) HasScope(required APIKeyScope) bool {
	for _, s := range v.Scopes {
		if s == ScopeAdmin || s == required {
			return true
		}
	}
	return false
}

// NewULID generates a canonical 26-character Crockford Base32 ULID using crypto/rand.
func NewULID() string {
	id, err := ulid.New(ulid.Timestamp(time.Now().UTC()), rand.Reader)
	if err != nil {
		panic(fmt.Sprintf("controlplane: generating ulid: %v", err))
	}
	return id.String()
}

// IsValidULID reports whether raw parses as a valid 26-character ULID.
func IsValidULID(raw string) bool {
	if len(raw) != 26 {
		return false
	}
	_, err := ulid.ParseStrict(raw)
	return err == nil
}

// NormalizeULID trims whitespace and returns the canonical uppercase Crockford Base32 ULID.
func NormalizeULID(raw string) (string, error) {
	trimmed := strings.TrimSpace(raw)
	if len(trimmed) != 26 {
		return "", fmt.Errorf("%w: invalid ulid: %s", ErrInvalidArgument, trimmed)
	}
	parsed, err := ulid.ParseStrict(trimmed)
	if err != nil {
		return "", fmt.Errorf("%w: invalid ulid: %s", ErrInvalidArgument, trimmed)
	}
	return parsed.String(), nil
}

// ProjectDBPath resolves <dataDir>/projects/<PROJECT_ULID>.duckdb after rejecting any non-ULID.
func ProjectDBPath(dataDir, projectID string) (string, error) {
	id, err := NormalizeULID(projectID)
	if err != nil {
		return "", err
	}
	return filepath.Join(dataDir, "projects", id+".duckdb"), nil
}

func IsValidSlug(slug string) bool {
	if len(slug) == 0 || len(slug) > 64 {
		return false
	}
	first := slug[0]
	if !isASCIILower(first) && !isASCIIDigit(first) {
		return false
	}
	for i := 0; i < len(slug); i++ {
		b := slug[i]
		if !isASCIILower(b) && !isASCIIDigit(b) && b != '-' && b != '_' {
			return false
		}
	}
	return true
}

func Slugify(name string) string {
	trimmed := strings.TrimSpace(name)
	capHint := len(trimmed)
	if capHint > 64 {
		capHint = 64
	}
	out := make([]byte, 0, capHint)
	prevDash := false
	for _, ch := range trimmed {
		lower := ch
		if lower >= 'A' && lower <= 'Z' {
			lower += 'a' - 'A'
		}
		if (lower >= 'a' && lower <= 'z') || (lower >= '0' && lower <= '9') {
			out = append(out, byte(lower))
			prevDash = false
		} else if !prevDash && len(out) > 0 {
			out = append(out, '-')
			prevDash = true
		}
		if len(out) >= 64 {
			break
		}
	}
	for len(out) > 0 && out[len(out)-1] == '-' {
		out = out[:len(out)-1]
	}
	if len(out) == 0 {
		return "project"
	}
	return string(out)
}

func isASCIILower(b byte) bool { return b >= 'a' && b <= 'z' }
func isASCIIDigit(b byte) bool { return b >= '0' && b <= '9' }
