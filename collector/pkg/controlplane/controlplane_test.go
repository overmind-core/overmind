package controlplane

import (
	"encoding/base64"
	"errors"
	"path/filepath"
	"regexp"
	"strings"
	"sync"
	"testing"
	"time"
)

func TestULIDAndProjectDBPath(t *testing.T) {
	id1 := NewULID()
	id2 := NewULID()
	if !IsValidULID(id1) || !IsValidULID(id2) {
		t.Fatalf("expected valid ULIDs, got %q and %q", id1, id2)
	}
	if id1 == id2 {
		t.Fatalf("expected unique ULIDs, got identical %q", id1)
	}
	if id1 != strings.ToUpper(id1) {
		t.Fatalf("expected uppercase canonical ULID, got %q", id1)
	}

	lower := strings.ToLower(id1)
	if !IsValidULID(lower) {
		t.Fatalf("expected lowercase ULID %q to be valid", lower)
	}
	norm, err := NormalizeULID("  " + lower + "\n")
	if err != nil {
		t.Fatalf("NormalizeULID failed: %v", err)
	}
	if norm != id1 {
		t.Fatalf("expected normalized ULID %q, got %q", id1, norm)
	}

	invalidULIDs := []string{
		"",
		"short",
		"01ARZ3NDEKTSV4RRFFQ69G5FAV_extra",
		"01ARZ3NDEKTSV4RRFFQ69G5FA!",
		"../escape",
		"ZZZZZZZZZZZZZZZZZZZZZZZZZZ", // timestamp overflow (> '7')
	}
	for _, bad := range invalidULIDs {
		if IsValidULID(bad) {
			t.Errorf("expected IsValidULID(%q) == false", bad)
		}
		if _, err := NormalizeULID(bad); !errors.Is(err, ErrInvalidArgument) {
			t.Errorf("expected ErrInvalidArgument for NormalizeULID(%q), got %v", bad, err)
		}
	}

	dbPath, err := ProjectDBPath("/data", lower)
	if err != nil {
		t.Fatalf("ProjectDBPath failed: %v", err)
	}
	wantPath := filepath.Join("/data", "projects", id1+".duckdb")
	if dbPath != wantPath {
		t.Fatalf("expected ProjectDBPath %q, got %q", wantPath, dbPath)
	}

	traversalInputs := []string{
		"../escape",
		"../../etc/passwd",
		"../../../../../../../etc/p", // exact 26-char path traversal attempt
		id1 + "/../other",
		"projects/" + id1,
		"",
	}
	for _, bad := range traversalInputs {
		if got, err := ProjectDBPath("/data", bad); !errors.Is(err, ErrInvalidArgument) {
			t.Errorf("expected path traversal %q rejected with ErrInvalidArgument, got path=%q err=%v", bad, got, err)
		}
	}
}

func TestSlugsAndEnums(t *testing.T) {
	if !IsValidSlug("support-copilot_1") || !IsValidSlug("0a") {
		t.Fatal("expected valid slugs to pass")
	}
	for _, bad := range []string{"", "-leading", "_leading", "Upper", "has space", "a/b", strings.Repeat("a", 65)} {
		if IsValidSlug(bad) {
			t.Errorf("expected IsValidSlug(%q) == false", bad)
		}
	}

	slugCases := map[string]string{
		"Support Copilot":       "support-copilot",
		"  Hello,   World!!!  ": "hello-world",
		"---":                   "project",
		"":                      "project",
		strings.Repeat("A", 80): strings.Repeat("a", 64),
		"Foo_Bar 123":           "foo-bar-123",
	}
	for in, want := range slugCases {
		if got := Slugify(in); got != want {
			t.Errorf("Slugify(%q) = %q, want %q", in, got, want)
		}
	}

	if !RoleOwner.CanManage() || !RoleAdmin.CanManage() {
		t.Fatal("owner and admin must be able to manage")
	}
	if RoleMember.CanManage() || RoleViewer.CanManage() {
		t.Fatal("member and viewer must not be able to manage")
	}
	if role, err := ParseMemberRole("  ADMIN "); err != nil || role != RoleAdmin {
		t.Fatalf("ParseMemberRole failed: role=%q err=%v", role, err)
	}
	if _, err := ParseMemberRole("superuser"); !errors.Is(err, ErrInvalidArgument) {
		t.Fatalf("expected ErrInvalidArgument for invalid role, got %v", err)
	}

	if scope, err := ParseAPIKeyScope(" Ingest "); err != nil || scope != ScopeIngest {
		t.Fatalf("ParseAPIKeyScope failed: scope=%q err=%v", scope, err)
	}
	if _, err := ParseAPIKeyScope("write"); !errors.Is(err, ErrInvalidArgument) {
		t.Fatalf("expected ErrInvalidArgument for invalid scope, got %v", err)
	}

	adminKey := VerifiedAPIKey{Scopes: []APIKeyScope{ScopeAdmin}}
	if !adminKey.HasScope(ScopeIngest) || !adminKey.HasScope(ScopeRead) || !adminKey.HasScope(ScopeAdmin) {
		t.Fatal("admin scope must satisfy all scopes")
	}
	readOnly := VerifiedAPIKey{Scopes: []APIKeyScope{ScopeRead}}
	if !readOnly.HasScope(ScopeRead) || readOnly.HasScope(ScopeIngest) || readOnly.HasScope(ScopeAdmin) {
		t.Fatal("read-only scope check failed")
	}
}

func TestArgon2idPHCHashAndRustInterop(t *testing.T) {
	if _, err := HashPassword("short7!"); !errors.Is(err, ErrInvalidArgument) {
		t.Fatalf("expected ErrInvalidArgument for short password, got %v", err)
	}

	hash, err := HashPassword("correct-horse-battery")
	if err != nil {
		t.Fatalf("HashPassword failed: %v", err)
	}
	if !strings.HasPrefix(hash, "$argon2id$v=19$m=19456,t=2,p=1$") {
		t.Fatalf("unexpected PHC prefix: %q", hash)
	}
	parts := strings.Split(hash, "$")
	if len(parts) != 6 {
		t.Fatalf("expected 6 PHC segments, got %d: %q", len(parts), hash)
	}
	salt, err := base64.RawStdEncoding.DecodeString(parts[4])
	if err != nil || len(salt) != 16 {
		t.Fatalf("expected 16-byte raw base64 salt, len=%d err=%v", len(salt), err)
	}
	digest, err := base64.RawStdEncoding.DecodeString(parts[5])
	if err != nil || len(digest) != 32 {
		t.Fatalf("expected 32-byte raw base64 hash, len=%d err=%v", len(digest), err)
	}

	if !VerifyPassword("correct-horse-battery", hash) {
		t.Fatal("VerifyPassword rejected valid password")
	}
	if VerifyPassword("wrong-password", hash) {
		t.Fatal("VerifyPassword accepted wrong password")
	}

	// Official PHC Argon2id test vectors from Rust argon2 v0.5 (tests/phc_strings.rs)
	// plus a known vector with packages/controlplane's exact m=19456,t=2,p=1 params.
	rustVectors := []struct {
		name     string
		password string
		phc      string
	}{
		{
			name:     "rust-argon2-0.5-phc-64MiB",
			password: "password",
			phc:      "$argon2id$v=19$m=65536,t=2,p=1$c29tZXNhbHQ$CTFhFdXPJO1aFaMaO6Mm5c8y7cJHAph8ArZWb2GRPPc",
		},
		{
			name:     "rust-argon2-0.5-phc-256MiB",
			password: "password",
			phc:      "$argon2id$v=19$m=262144,t=2,p=1$c29tZXNhbHQ$eP4eyR+zqlZX1y5xCFTkw9m5GYx0L5YWwvCFvtlbLow",
		},
	}
	for _, vec := range rustVectors {
		if !VerifyPassword(vec.password, vec.phc) {
			t.Fatalf("failed to verify Rust argon2 0.5 PHC vector %s", vec.name)
		}
		if VerifyPassword("sassword", vec.phc) {
			t.Fatalf("accepted wrong password for Rust argon2 0.5 PHC vector %s", vec.name)
		}
	}

	// Verify PHC string without explicit v=19 segment and with reordered params.
	noVersion := "$argon2id$t=2,p=1,m=65536$c29tZXNhbHQ$CTFhFdXPJO1aFaMaO6Mm5c8y7cJHAph8ArZWb2GRPPc"
	if !VerifyPassword("password", noVersion) {
		t.Fatal("failed to verify valid PHC hash with omitted version and reordered params")
	}

	// Reject malformed / unsupported PHC strings.
	badHashes := []string{
		"",
		"not-a-phc-hash",
		"$argon2i$v=19$m=65536,t=1,p=1$c29tZXNhbHQAAAAAAAAAAA$+r0d29hqEB0yasKr55ZgICsQGSkl0v0kgwhd+U3wyRo",
		"$argon2d$v=19$m=65536,t=2,p=1$YzI5dFpYTmhiSFFBQUFBQUFBQUFBQQ$Jxy74cswY2mq9y+u+iJcJy8EqOp4t/C7DWDzGwGB3IM",
		"$argon2id$v=16$m=65536,t=2,p=1$c29tZXNhbHQ$CTFhFdXPJO1aFaMaO6Mm5c8y7cJHAph8ArZWb2GRPPc",
		"$argon2id$v=19$m=0,t=2,p=1$c29tZXNhbHQ$CTFhFdXPJO1aFaMaO6Mm5c8y7cJHAph8ArZWb2GRPPc",
		"$argon2id$v=19$m=65536,t=0,p=1$c29tZXNhbHQ$CTFhFdXPJO1aFaMaO6Mm5c8y7cJHAph8ArZWb2GRPPc",
		"$argon2id$v=19$m=65536,t=2,p=0$c29tZXNhbHQ$CTFhFdXPJO1aFaMaO6Mm5c8y7cJHAph8ArZWb2GRPPc",
		"$argon2id$v=19$m=65536,t=2,p=1$***invalid-b64***$CTFhFdXPJO1aFaMaO6Mm5c8y7cJHAph8ArZWb2GRPPc",
		"$argon2id$v=19$m=65536,t=2,p=1$c29tZXNhbHQ$***invalid-b64***",
		"$argon2id$v=19$m=19456,t=2,p=1,x=1$c29tZXNhbHQ$CTFhFdXPJO1aFaMaO6Mm5c8y7cJHAph8ArZWb2GRPPc",
		"$argon2id$v=19$m=19456,m=19456,t=2,p=1$c29tZXNhbHQ$CTFhFdXPJO1aFaMaO6Mm5c8y7cJHAph8ArZWb2GRPPc",
	}
	for _, bad := range badHashes {
		if VerifyPassword("password", bad) {
			t.Errorf("VerifyPassword unexpectedly accepted malformed hash %q", bad)
		}
	}
}

func TestTokenFormatsAndSHA256(t *testing.T) {
	sessRe := regexp.MustCompile(`^om_sess_[0-9a-f]{64}$`)
	tok, err := GenerateSessionToken()
	if err != nil {
		t.Fatalf("GenerateSessionToken failed: %v", err)
	}
	if !sessRe.MatchString(tok) {
		t.Fatalf("session token %q does not match expected format", tok)
	}

	prefixRe := regexp.MustCompile(`^om_live_[0-9a-f]{8}$`)
	keyRe := regexp.MustCompile(`^om_live_[0-9a-f]{8}_[0-9a-f]{64}$`)
	prefix, rawKey, err := GenerateAPIKey()
	if err != nil {
		t.Fatalf("GenerateAPIKey failed: %v", err)
	}
	if !prefixRe.MatchString(prefix) {
		t.Fatalf("api key prefix %q does not match expected format", prefix)
	}
	if !keyRe.MatchString(rawKey) || !strings.HasPrefix(rawKey, prefix+"_") {
		t.Fatalf("api key %q does not match prefix %q and expected format", rawKey, prefix)
	}

	if got := SHA256Hex("hello"); got != "2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824" {
		t.Fatalf("unexpected SHA256Hex(hello): %s", got)
	}
}

func TestUsersAuthAndSessions(t *testing.T) {
	store, err := OpenInMemory()
	if err != nil {
		t.Fatalf("OpenInMemory failed: %v", err)
	}
	defer store.Close()

	user, err := store.RegisterUser("Alice@Example.com ", "correct-horse-battery", "Alice")
	if err != nil {
		t.Fatalf("RegisterUser failed: %v", err)
	}
	if !IsValidULID(user.ID) {
		t.Fatalf("expected valid ULID, got %q", user.ID)
	}
	if user.Email != "alice@example.com" || user.DisplayName != "Alice" {
		t.Fatalf("unexpected user fields: %+v", user)
	}

	// Duplicate email -> ErrConflict
	if _, err := store.RegisterUser("alice@example.com", "another-secret", "Alice 2"); !errors.Is(err, ErrConflict) {
		t.Fatalf("expected ErrConflict on duplicate email, got %v", err)
	}

	// Default display name falls back to email local part
	bob, err := store.RegisterUser("bob@example.com", "supersecret123", "   ")
	if err != nil {
		t.Fatalf("RegisterUser bob failed: %v", err)
	}
	if bob.DisplayName != "bob" {
		t.Fatalf("expected fallback display name 'bob', got %q", bob.DisplayName)
	}

	// Lookup helpers
	fetched, err := store.GetUser(strings.ToLower(user.ID))
	if err != nil || fetched == nil || fetched.ID != user.ID {
		t.Fatalf("GetUser failed: user=%+v err=%v", fetched, err)
	}
	fetchedByEmail, err := store.GetUserByEmail(" ALICE@EXAMPLE.COM ")
	if err != nil || fetchedByEmail == nil || fetchedByEmail.ID != user.ID {
		t.Fatalf("GetUserByEmail failed: user=%+v err=%v", fetchedByEmail, err)
	}
	missing, err := store.GetUser(NewULID())
	if err != nil || missing != nil {
		t.Fatalf("expected nil user for missing ULID, got user=%+v err=%v", missing, err)
	}

	// Authentication
	authed, err := store.AuthenticateUser("alice@example.com", "correct-horse-battery")
	if err != nil || authed.ID != user.ID {
		t.Fatalf("AuthenticateUser failed: user=%+v err=%v", authed, err)
	}
	if _, err := store.AuthenticateUser("alice@example.com", "wrong-password"); !errors.Is(err, ErrUnauthorized) {
		t.Fatalf("expected ErrUnauthorized on wrong password, got %v", err)
	}
	if _, err := store.AuthenticateUser("nobody@example.com", "wrong-password"); !errors.Is(err, ErrUnauthorized) {
		t.Fatalf("expected ErrUnauthorized on unknown email, got %v", err)
	}

	// Sessions
	sess, token, err := store.CreateSession(user.ID, 0)
	if err != nil {
		t.Fatalf("CreateSession failed: %v", err)
	}
	if !IsValidULID(sess.ID) || !strings.HasPrefix(token, "om_sess_") {
		t.Fatalf("unexpected session: id=%q token=%q", sess.ID, token)
	}
	if sess.ExpiresAtMs-sess.CreatedAtMs != DefaultSessionTTL.Milliseconds() {
		t.Fatalf("expected default 30d TTL, got %d ms", sess.ExpiresAtMs-sess.CreatedAtMs)
	}

	// Short custom TTL clamps to 60s minimum
	shortSess, _, err := store.CreateSession(user.ID, 5*time.Second)
	if err != nil {
		t.Fatalf("CreateSession short TTL failed: %v", err)
	}
	if shortSess.ExpiresAtMs-shortSess.CreatedAtMs != minSessionTTLMs {
		t.Fatalf("expected clamped 60s TTL, got %d ms", shortSess.ExpiresAtMs-shortSess.CreatedAtMs)
	}

	// Nonexistent user -> ErrNotFound
	if _, _, err := store.CreateSession(NewULID(), 0); !errors.Is(err, ErrNotFound) {
		t.Fatalf("expected ErrNotFound for unknown user session, got %v", err)
	}

	// Verify session
	vSess, vUser, err := store.VerifySession(" " + token + " ")
	if err != nil || vSess == nil || vUser == nil || vSess.ID != sess.ID || vUser.ID != user.ID {
		t.Fatalf("VerifySession failed: sess=%+v user=%+v err=%v", vSess, vUser, err)
	}

	// Revoke session
	revoked, err := store.RevokeSession(token)
	if err != nil || !revoked {
		t.Fatalf("expected RevokeSession == true, got %v err=%v", revoked, err)
	}
	revokedAgain, err := store.RevokeSession(token)
	if err != nil || revokedAgain {
		t.Fatalf("expected second RevokeSession == false, got %v err=%v", revokedAgain, err)
	}
	vSess, vUser, err = store.VerifySession(token)
	if err != nil || vSess != nil || vUser != nil {
		t.Fatalf("expected revoked session to fail verification, got sess=%+v user=%+v err=%v", vSess, vUser, err)
	}

	// Expired session fails verification
	expSess, expToken, err := store.CreateSession(user.ID, 0)
	if err != nil {
		t.Fatalf("CreateSession failed: %v", err)
	}
	if _, err := store.db.Exec(`UPDATE sessions SET expires_at_ms = ? WHERE id = ?`, nowMs()-1000, expSess.ID); err != nil {
		t.Fatalf("expiring session in test db: %v", err)
	}
	vSess, vUser, err = store.VerifySession(expToken)
	if err != nil || vSess != nil || vUser != nil {
		t.Fatalf("expected expired session to return nil, got sess=%+v user=%+v err=%v", vSess, vUser, err)
	}

	// Disabled user cannot authenticate or verify session
	_, activeToken, err := store.CreateSession(bob.ID, 0)
	if err != nil {
		t.Fatalf("CreateSession bob failed: %v", err)
	}
	if _, err := store.db.Exec(`UPDATE users SET disabled_at_ms = ? WHERE id = ?`, nowMs(), bob.ID); err != nil {
		t.Fatalf("disabling bob: %v", err)
	}
	if _, err := store.AuthenticateUser("bob@example.com", "supersecret123"); !errors.Is(err, ErrUnauthorized) {
		t.Fatalf("expected ErrUnauthorized for disabled user, got %v", err)
	}
	vSess, vUser, err = store.VerifySession(activeToken)
	if err != nil || vSess != nil || vUser != nil {
		t.Fatalf("expected disabled user session to return nil, got sess=%+v user=%+v err=%v", vSess, vUser, err)
	}
}

func TestProjectsMembersAndAPIKeys(t *testing.T) {
	store, err := OpenInMemory()
	if err != nil {
		t.Fatalf("OpenInMemory failed: %v", err)
	}
	defer store.Close()

	// EnsureDefaultProject is idempotent and uses SystemOwnerULID
	def1, err := store.EnsureDefaultProject()
	if err != nil {
		t.Fatalf("EnsureDefaultProject failed: %v", err)
	}
	def2, err := store.EnsureDefaultProject()
	if err != nil {
		t.Fatalf("EnsureDefaultProject second call failed: %v", err)
	}
	if def1.ID != def2.ID || def1.Slug != "default" || def1.OwnerUserID != SystemOwnerULID {
		t.Fatalf("unexpected default project: %+v vs %+v", def1, def2)
	}

	alice, err := store.RegisterUser("alice@overmind.ai", "supersecret123", "Alice")
	if err != nil {
		t.Fatalf("register alice: %v", err)
	}
	bob, err := store.RegisterUser("bob@overmind.ai", "supersecret456", "Bob")
	if err != nil {
		t.Fatalf("register bob: %v", err)
	}

	projA, err := store.CreateProject("Support Copilot", "", alice.ID)
	if err != nil {
		t.Fatalf("create projA: %v", err)
	}
	projB, err := store.CreateProject("Code Agent", "code-agent", bob.ID)
	if err != nil {
		t.Fatalf("create projB: %v", err)
	}
	if !IsValidULID(projA.ID) || projA.Slug != "support-copilot" || projA.ID == projB.ID {
		t.Fatalf("unexpected projects: %+v, %+v", projA, projB)
	}

	// Duplicate slug -> ErrConflict
	if _, err := store.CreateProject("Another", "code-agent", alice.ID); !errors.Is(err, ErrConflict) {
		t.Fatalf("expected ErrConflict for duplicate slug, got %v", err)
	}

	// UpdateProject
	updatedA, err := store.UpdateProject(projA.ID, "Support Copilot v2")
	if err != nil || updatedA.Name != "Support Copilot v2" {
		t.Fatalf("UpdateProject failed: proj=%+v err=%v", updatedA, err)
	}
	if _, err := store.UpdateProject(NewULID(), "Missing"); !errors.Is(err, ErrNotFound) {
		t.Fatalf("expected ErrNotFound for updating missing project, got %v", err)
	}

	// ListAllProjects & ListProjectsForUser
	allProjects, err := store.ListAllProjects()
	if err != nil || len(allProjects) != 3 {
		t.Fatalf("expected 3 projects total, got %d err=%v", len(allProjects), err)
	}
	aliceProjects, err := store.ListProjectsForUser(alice.ID)
	if err != nil || len(aliceProjects) != 2 { // default (system) + projA
		t.Fatalf("expected 2 projects for alice, got %d err=%v", len(aliceProjects), err)
	}

	// Memberships
	role, ok, err := store.CheckMembership(projA.ID, alice.ID)
	if err != nil || !ok || role != RoleOwner {
		t.Fatalf("expected alice owner of projA, got role=%q ok=%v err=%v", role, ok, err)
	}
	role, ok, err = store.CheckMembership(def1.ID, bob.ID)
	if err != nil || !ok || role != RoleOwner {
		t.Fatalf("expected system project to grant owner role, got role=%q ok=%v err=%v", role, ok, err)
	}
	_, ok, err = store.CheckMembership(projA.ID, bob.ID)
	if err != nil || ok {
		t.Fatalf("expected bob not member of projA, got ok=%v err=%v", ok, err)
	}

	m1, err := store.AddMember(projA.ID, bob.ID, MemberRole("member"))
	if err != nil {
		t.Fatalf("AddMember failed: %v", err)
	}
	if m1.Email == nil || *m1.Email != "bob@overmind.ai" {
		t.Fatalf("expected joined email on member, got %+v", m1)
	}
	// Upsert role preserves row ID
	m2, err := store.AddMember(projA.ID, bob.ID, RoleAdmin)
	if err != nil {
		t.Fatalf("AddMember upsert failed: %v", err)
	}
	if m2.ID != m1.ID || m2.Role != RoleAdmin {
		t.Fatalf("expected upsert to preserve ID %q and update role to admin, got %+v", m1.ID, m2)
	}
	role, ok, err = store.CheckMembership(projA.ID, bob.ID)
	if err != nil || !ok || role != RoleAdmin {
		t.Fatalf("expected bob admin of projA, got role=%q ok=%v err=%v", role, ok, err)
	}
	members, err := store.ListMembers(projA.ID)
	if err != nil || len(members) != 2 {
		t.Fatalf("expected 2 members on projA, got %d err=%v", len(members), err)
	}
	removed, err := store.RemoveMember(projA.ID, bob.ID)
	if err != nil || !removed {
		t.Fatalf("RemoveMember failed: removed=%v err=%v", removed, err)
	}
	removedAgain, err := store.RemoveMember(projA.ID, bob.ID)
	if err != nil || removedAgain {
		t.Fatalf("expected second RemoveMember == false, got %v err=%v", removedAgain, err)
	}

	// API Keys: creation, deduplication, verification, cache hit, revocation, project deletion
	createdA, err := store.CreateAPIKey(projA.ID, "prod ingest", []APIKeyScope{ScopeIngest, ScopeRead, ScopeIngest})
	if err != nil {
		t.Fatalf("CreateAPIKey failed: %v", err)
	}
	if !strings.HasPrefix(createdA.RawKey, createdA.Key.KeyPrefix+"_") {
		t.Fatalf("raw key %q missing prefix %q", createdA.RawKey, createdA.Key.KeyPrefix)
	}
	if len(createdA.Key.Scopes) != 2 {
		t.Fatalf("expected deduplicated 2 scopes, got %v", createdA.Key.Scopes)
	}

	verified, err := store.VerifyAPIKey(createdA.RawKey)
	if err != nil || verified == nil {
		t.Fatalf("VerifyAPIKey failed: verified=%+v err=%v", verified, err)
	}
	if verified.ProjectID != projA.ID || !verified.HasScope(ScopeIngest) || verified.HasScope(ScopeAdmin) {
		t.Fatalf("unexpected verified key: %+v", verified)
	}

	// Confirm last_used_at_ms was recorded in DB
	keysA, err := store.ListAPIKeys(projA.ID)
	if err != nil || len(keysA) != 1 || keysA[0].LastUsedAtMs == nil {
		t.Fatalf("expected 1 key with last_used_at_ms set, got %+v err=%v", keysA, err)
	}

	// Prove hot-path cache hit skips DB: revoke directly in SQL behind the store's back,
	// VerifyAPIKey must still return the cached entry until invalidated.
	if _, err := store.db.Exec(`UPDATE project_api_keys SET revoked_at_ms = ? WHERE id = ?`, nowMs(), createdA.Key.ID); err != nil {
		t.Fatalf("sql revoke failed: %v", err)
	}
	cachedHit, err := store.VerifyAPIKey(createdA.RawKey)
	if err != nil || cachedHit == nil || cachedHit.KeyID != createdA.Key.ID {
		t.Fatalf("expected TTL cache hit without DB read, got %+v err=%v", cachedHit, err)
	}

	// Reset revoked_at_ms so RevokeAPIKey exercises full revoke + cache invalidation
	if _, err := store.db.Exec(`UPDATE project_api_keys SET revoked_at_ms = NULL WHERE id = ?`, createdA.Key.ID); err != nil {
		t.Fatalf("sql reset failed: %v", err)
	}
	revoked, err := store.RevokeAPIKey(projA.ID, createdA.Key.ID)
	if err != nil || !revoked {
		t.Fatalf("expected RevokeAPIKey == true, got %v err=%v", revoked, err)
	}
	afterRevoke, err := store.VerifyAPIKey(createdA.RawKey)
	if err != nil || afterRevoke != nil {
		t.Fatalf("expected revoked key to miss immediately, got %+v err=%v", afterRevoke, err)
	}

	// Deleting a project soft-deletes it, revokes its keys, and clears cache immediately
	createdB, err := store.CreateAPIKey(projB.ID, "key b", []APIKeyScope{ScopeIngest})
	if err != nil {
		t.Fatalf("CreateAPIKey projB: %v", err)
	}
	if v, err := store.VerifyAPIKey(createdB.RawKey); err != nil || v == nil {
		t.Fatalf("expected projB key valid before delete, got %+v err=%v", v, err)
	}
	deleted, err := store.DeleteProject(projB.ID)
	if err != nil || !deleted {
		t.Fatalf("expected DeleteProject == true, got %v err=%v", deleted, err)
	}
	deletedAgain, err := store.DeleteProject(projB.ID)
	if err != nil || deletedAgain {
		t.Fatalf("expected second DeleteProject == false, got %v err=%v", deletedAgain, err)
	}
	if v, err := store.VerifyAPIKey(createdB.RawKey); err != nil || v != nil {
		t.Fatalf("expected projB key rejected after project delete, got %+v err=%v", v, err)
	}
	if p, err := store.GetProject(projB.ID); err != nil || p != nil {
		t.Fatalf("expected deleted project hidden from GetProject, got %+v err=%v", p, err)
	}
}

func TestFilePersistenceAndPragmas(t *testing.T) {
	dbFile := filepath.Join(t.TempDir(), "nested", "controlplane.db")
	store, err := Open(dbFile)
	if err != nil {
		t.Fatalf("Open failed: %v", err)
	}

	var journalMode string
	if err := store.db.QueryRow(`PRAGMA journal_mode`).Scan(&journalMode); err != nil {
		t.Fatalf("PRAGMA journal_mode: %v", err)
	}
	if !strings.EqualFold(journalMode, "wal") {
		t.Fatalf("expected journal_mode=wal, got %q", journalMode)
	}
	var fk int
	if err := store.db.QueryRow(`PRAGMA foreign_keys`).Scan(&fk); err != nil {
		t.Fatalf("PRAGMA foreign_keys: %v", err)
	}
	if fk != 0 {
		t.Fatalf("expected foreign_keys=0, got %d", fk)
	}

	proj, err := store.CreateProject("Persisted", "", "")
	if err != nil {
		t.Fatalf("CreateProject: %v", err)
	}
	if err := store.Close(); err != nil {
		t.Fatalf("Close: %v", err)
	}

	reopened, err := Open(dbFile)
	if err != nil {
		t.Fatalf("reopen failed: %v", err)
	}
	defer reopened.Close()

	got, err := reopened.GetProject(proj.ID)
	if err != nil || got == nil || got.Slug != "persisted" {
		t.Fatalf("expected persisted project after reopen, got %+v err=%v", got, err)
	}
}

func TestSQLiteSchemaZeroForeignKeys(t *testing.T) {
	store, err := OpenInMemory()
	if err != nil {
		t.Fatalf("OpenInMemory failed: %v", err)
	}
	defer store.Close()

	rows, err := store.db.Query(`SELECT name, sql FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'`)
	if err != nil {
		t.Fatalf("query sqlite_master tables: %v", err)
	}
	defer rows.Close()

	wantTables := map[string]bool{
		"users":            false,
		"sessions":         false,
		"projects":         false,
		"project_members":  false,
		"project_api_keys": false,
	}
	for rows.Next() {
		var name, ddl string
		if err := rows.Scan(&name, &ddl); err != nil {
			t.Fatalf("scan sqlite_master: %v", err)
		}
		if _, expected := wantTables[name]; !expected {
			t.Errorf("unexpected table %q in schema", name)
		}
		wantTables[name] = true

		upper := strings.ToUpper(ddl)
		if strings.Contains(upper, "FOREIGN KEY") || strings.Contains(upper, "REFERENCES") {
			t.Errorf("table %q must not define foreign keys: %s", name, ddl)
		}
	}
	if err := rows.Err(); err != nil {
		t.Fatalf("rows.Err: %v", err)
	}
	for tbl, found := range wantTables {
		if !found {
			t.Errorf("missing expected table %q", tbl)
		}
		fkRows, err := store.db.Query(`PRAGMA foreign_key_list(` + tbl + `)`)
		if err != nil {
			t.Fatalf("PRAGMA foreign_key_list(%s): %v", tbl, err)
		}
		if fkRows.Next() {
			t.Errorf("table %q has foreign key entries in PRAGMA foreign_key_list", tbl)
		}
		fkRows.Close()
	}

	idxRows, err := store.db.Query(`SELECT name FROM sqlite_master WHERE type = 'index' AND name NOT LIKE 'sqlite_%'`)
	if err != nil {
		t.Fatalf("query sqlite_master indexes: %v", err)
	}
	defer idxRows.Close()

	wantIndexes := map[string]bool{
		"sessions_user_idx":            false,
		"projects_owner_idx":           false,
		"project_members_user_idx":     false,
		"project_api_keys_project_idx": false,
	}
	for idxRows.Next() {
		var name string
		if err := idxRows.Scan(&name); err != nil {
			t.Fatalf("scan index name: %v", err)
		}
		wantIndexes[name] = true
	}
	for idx, found := range wantIndexes {
		if !found {
			t.Errorf("missing expected index %q", idx)
		}
	}
}

func TestVerifyAPIKeyConcurrentRace(t *testing.T) {
	store, err := OpenInMemory()
	if err != nil {
		t.Fatalf("OpenInMemory failed: %v", err)
	}
	defer store.Close()

	store.WithAPIKeyCacheTTL(50 * time.Millisecond)

	proj, err := store.CreateProject("Concurrent", "", "")
	if err != nil {
		t.Fatalf("CreateProject: %v", err)
	}
	keyKeep, err := store.CreateAPIKey(proj.ID, "steady", []APIKeyScope{ScopeIngest, ScopeRead})
	if err != nil {
		t.Fatalf("CreateAPIKey steady: %v", err)
	}
	keyRevoke, err := store.CreateAPIKey(proj.ID, "ephemeral", []APIKeyScope{ScopeIngest})
	if err != nil {
		t.Fatalf("CreateAPIKey ephemeral: %v", err)
	}

	const workers = 16
	const iters = 150

	var wg sync.WaitGroup
	wg.Add(workers + 1)

	for w := 0; w < workers; w++ {
		go func(id int) {
			defer wg.Done()
			for i := 0; i < iters; i++ {
				v, err := store.VerifyAPIKey(keyKeep.RawKey)
				if err != nil {
					t.Errorf("worker %d: VerifyAPIKey(steady) error: %v", id, err)
					return
				}
				if v == nil || v.ProjectID != proj.ID || !v.HasScope(ScopeIngest) {
					t.Errorf("worker %d: unexpected verified key: %+v", id, v)
					return
				}
				// Mutating caller's returned slice must not race with cached slice.
				v.Scopes[0] = ScopeAdmin

				if _, err := store.VerifyAPIKey(keyRevoke.RawKey); err != nil {
					t.Errorf("worker %d: VerifyAPIKey(ephemeral) error: %v", id, err)
					return
				}
			}
		}(w)
	}

	go func() {
		defer wg.Done()
		time.Sleep(5 * time.Millisecond)
		if _, err := store.RevokeAPIKey(proj.ID, keyRevoke.Key.ID); err != nil {
			t.Errorf("RevokeAPIKey failed: %v", err)
		}
	}()

	wg.Wait()

	// After goroutines finish, revoked key must not verify.
	v, err := store.VerifyAPIKey(keyRevoke.RawKey)
	if err != nil || v != nil {
		t.Fatalf("expected revoked key nil after concurrent test, got %+v err=%v", v, err)
	}
}
