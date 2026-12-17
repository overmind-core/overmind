"""Django settings for pytest."""

from __future__ import annotations

import os

# Parent settings require these at import; stub for hermetic CI.
os.environ.setdefault("AWS_BUCKET_NAME", "test-ft-bucket")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
os.environ.setdefault("INFERENCE_API_URL", "http://inference.test")
os.environ.setdefault("INFERENCE_API_KEY", "testing")
os.environ.setdefault("FINETUNING_BACKEND", "modal")
os.environ.setdefault("HF_TOKEN", "testing")
os.environ.setdefault("MODAL_ENVIRONMENT", "overmind-dev")
os.environ.setdefault("MODAL_TOKEN_ID", "testing")
os.environ.setdefault("MODAL_TOKEN_SECRET", "testing")
os.environ.setdefault("OPENROUTER_API_KEY", "testing")
os.environ.setdefault("SANDBOX_URL", "http://sandbox.test")
os.environ.setdefault("SANDBOX_TOKEN", "testing")
# FileField storage stays local in tests even if .env opts into hosted S3.
os.environ["AWS_STORAGE_BUCKET_NAME"] = ""
os.environ["AWS_STATIC_BUCKET_NAME"] = ""
os.environ["AWS_S3_CUSTOM_DOMAIN"] = ""

from overbae.settings import *  # noqa: E402, F403

# The suite runs workspaces on the native sandbox server it starts; the Modal provider runs
# against tests/fakes here and against Modal itself in the Workspaces workflow.
WORKSPACE_PROVIDER = "native"

# Only a separately spawned load-test API owns its database connections.
if not os.environ.get("OVERMIND_LOAD_WORKER_DATABASE"):
    ASGI_DATABASE_POOL_SIZE = 0

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        # A worktree sets its own name, so parallel suites never share or drop one database.
        "NAME": os.environ.get("POSTGRES_DB", "overbae"),
        "USER": os.environ.get("POSTGRES_USER", "overbae"),
        "PASSWORD": os.environ.get("POSTGRES_PASSWORD", "overbae"),
        "HOST": os.environ.get("TEST_POSTGRES_HOST", "localhost"),
        "PORT": os.environ.get("TEST_POSTGRES_PORT", "5432"),
    }
}

# Keep tests hermetic — never export Langfuse capability telemetry from the suite
# (the parent settings may have picked up real keys from a local .env).
LANGFUSE_PUBLIC_KEY = ""
LANGFUSE_SECRET_KEY = ""

# Never inherit live analytics/Slack destinations from a developer's local .env.
# The focused tests explicitly enable their fake destinations when required.
POSTHOG_PROJECT_TOKEN = ""
POSTHOG_PERSONAL_API_KEY = ""
POSTHOG_PROJECT_ID = ""
SLACK_BOT_TOKEN = ""
SLACK_SIGNING_SECRET = ""
OVERWATCH_AGENT_ENABLED = False
OVERWATCH_SLACK_ALLOWED_USER_IDS = ""

# Remaining-credit billing on unless a test clears the key.
STRIPE_SECRET_KEY = "sk_test_billing"

# overbae.urls registers internal Overwatch metrics only when this is set at import.
SALES_DASHBOARD_TOKEN = "sales-test-token"

# Local .env often points Celery at docker Redis, and an unmocked `.delay()` burns
# ~20s on connect timeout. Celery reads CELERY_BROKER_URL from os.environ above app
# config, so the env copy is overwritten too. In-memory transport accepts publishes
# without running task bodies (no ALWAYS_EAGER).
JOURNEY_REDIS_URL = os.environ.get("TEST_REDIS_URL", "")
CELERY_BROKER_URL = JOURNEY_REDIS_URL or "memory://"
CELERY_RESULT_BACKEND = JOURNEY_REDIS_URL or "cache+memory://"
os.environ["CELERY_BROKER_URL"] = CELERY_BROKER_URL
os.environ["CELERY_RESULT_BACKEND"] = CELERY_RESULT_BACKEND


def _journey_cache_url(url: str) -> str:
    base, db = url.rsplit("/", 1)
    if int(db) == 13:
        raise ValueError(
            "Redis broker 13 would clear load broker 12 as its cache. Use a disjoint broker/cache pair."
        )
    return f"{base}/{int(db) - 1}"


CACHES = {
    "default": (
        {
            "BACKEND": "django.core.cache.backends.redis.RedisCache",
            "LOCATION": _journey_cache_url(JOURNEY_REDIS_URL),
        }
        if JOURNEY_REDIS_URL
        else {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}
    )
}

# PBKDF2 makes every create_user ~80ms; MD5 is fine for hermetic unit tests.
PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]
RESEARCH_TELEMETRY_API_KEY = ""
RESEARCH_TELEMETRY_API_URL = ""
RESEARCH_TELEMETRY_PROJECT_ID = ""
RESEARCH_TELEMETRY_CAPTURE_PAYLOADS = False
RESEARCH_CALLBACK_URL = "http://api.test/api/internal/research"
# No container engine answers here: an agent turn waits, as it does when the engine is down.
RESEARCH_EXECUTOR = "docker"
RESEARCH_DOCKER_SOCKET = "/nonexistent/overmind-tests/docker.sock"
