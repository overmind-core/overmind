package signals

import (
	"strings"
	"testing"
)

func TestRedactsSecrets(t *testing.T) {
	raw := "key=sk-proj-abc123456789 tok=ghp_1234567890abcdef aws=AKIAIOSFODNN7EXAMPLE auth=Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"
	kinds := FindSecretMatches(raw)
	if strings.Join(kinds, ",") != "api_key,github_token,aws_access_key,bearer_token" {
		t.Fatal(kinds)
	}
	redacted := RedactSecrets(raw)
	for _, secret := range []string{"sk-proj-abc123456789", "ghp_1234567890abcdef", "AKIAIOSFODNN7EXAMPLE", "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"} {
		if strings.Contains(redacted, secret) {
			t.Fatal(redacted)
		}
	}
	if !strings.Contains(redacted, "Bearer [REDACTED]") || !strings.Contains(redacted, "key=[REDACTED]") {
		t.Fatal(redacted)
	}
}

func TestIgnoresSkDashWords(t *testing.T) {
	if len(FindSecretMatches("task-manager desk-1234567890")) != 0 {
		t.Fatal("false secret")
	}
}

func TestClipAfterRedact(t *testing.T) {
	long := strings.Repeat("a", 495) + " sk-live-secret123456"
	clipped := ClipAndRedact(long, 500)
	if strings.Contains(clipped, "sk-live") || len([]rune(clipped)) > 501 {
		t.Fatalf("%d %s", len([]rune(clipped)), clipped)
	}
}
