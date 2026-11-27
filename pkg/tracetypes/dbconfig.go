package tracetypes

import (
	"os"
	"strconv"
	"strings"
)

// DuckDbConfig is the per-store resource settings loaded from the environment.
type DuckDbConfig struct {
	MemoryLimit  *string
	Threads      *int
	ReadPoolSize int
}

func DuckDbConfigFromEnv(memoryEnvVar string, defaultReadPool int) DuckDbConfig {
	memory := nonemptyEnv(memoryEnvVar)
	if memory == "" {
		memory = nonemptyEnv("DUCKDB_MEMORY_LIMIT")
	}
	var mem *string
	if memory != "" && IsValidMemoryLimit(strings.TrimSpace(memory)) {
		t := strings.TrimSpace(memory)
		mem = &t
	}

	var threads *int
	if raw := strings.TrimSpace(os.Getenv("DUCKDB_THREADS")); raw != "" {
		if n, err := strconv.Atoi(raw); err == nil && n >= 1 {
			if n > 64 {
				n = 64
			}
			threads = &n
		}
	}

	pool := defaultReadPool
	if pool < 1 {
		pool = 1
	}
	if pool > 16 {
		pool = 16
	}
	if raw := strings.TrimSpace(os.Getenv("DUCKDB_READ_POOL_SIZE")); raw != "" {
		if n, err := strconv.Atoi(raw); err == nil {
			if n < 1 {
				n = 1
			}
			if n > 16 {
				n = 16
			}
			pool = n
		}
	}
	return DuckDbConfig{MemoryLimit: mem, Threads: threads, ReadPoolSize: pool}
}

// IsValidMemoryLimit matches ^\d+(KB|MB|GB|KiB|MiB|GiB)$ with a positive value.
func IsValidMemoryLimit(val string) bool {
	units := []string{"KiB", "MiB", "GiB", "KB", "MB", "GB"}
	var digits string
	found := false
	for _, unit := range units {
		if strings.HasSuffix(val, unit) {
			digits = strings.TrimSuffix(val, unit)
			found = true
			break
		}
	}
	if !found || digits == "" || len(digits) > 10 {
		return false
	}
	for i := 0; i < len(digits); i++ {
		if digits[i] < '0' || digits[i] > '9' {
			return false
		}
	}
	n, err := strconv.ParseUint(digits, 10, 64)
	return err == nil && n > 0
}

func nonemptyEnv(key string) string {
	v := strings.TrimSpace(os.Getenv(key))
	return v
}
