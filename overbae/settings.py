import logging
import math
import os
import sys
from datetime import timedelta
from pathlib import Path

from corsheaders.defaults import default_headers
from django.core.exceptions import ImproperlyConfigured
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent

logger = logging.getLogger(__name__)
# No-op in production, where the vars are injected.
load_dotenv(BASE_DIR / ".env")

SECRET_KEY = os.environ.get(
    "DJANGO_SECRET_KEY",
    "django-insecure-ittjx5jmh&^k%)8k@ux6h7)6xlz**!bh$7c1o=r4h3tmg$ivnu",
)

DEBUG = os.environ.get("DJANGO_DEBUG", "False") == "True"

AGENT_SPECIALIST_MAX_ITERATIONS = int(os.environ.get("AGENT_SPECIALIST_MAX_ITERATIONS", "250"))
if AGENT_SPECIALIST_MAX_ITERATIONS < 1:
    raise ValueError("AGENT_SPECIALIST_MAX_ITERATIONS must be positive")

WORKSHOP_PROJECT_CONCURRENCY = int(os.environ.get("WORKSHOP_PROJECT_CONCURRENCY", "2"))
DATASET_LANDING_MAX_IN_FLIGHT = int(os.environ.get("DATASET_LANDING_MAX_IN_FLIGHT", "8"))
DATASET_QUERY_TIMEOUT_SECONDS = float(os.environ.get("DATASET_QUERY_TIMEOUT_SECONDS", "10"))
DATASET_QUERY_MAX_IN_FLIGHT = int(os.environ.get("DATASET_QUERY_MAX_IN_FLIGHT", "8"))
DATASET_QUERY_PROJECT_CONCURRENCY = int(os.environ.get("DATASET_QUERY_PROJECT_CONCURRENCY", "2"))
if (
    DATASET_QUERY_TIMEOUT_SECONDS <= 0
    or not math.isfinite(DATASET_QUERY_TIMEOUT_SECONDS)
    or DATASET_QUERY_PROJECT_CONCURRENCY < 1
    or DATASET_QUERY_MAX_IN_FLIGHT < DATASET_QUERY_PROJECT_CONCURRENCY
):
    raise ImproperlyConfigured("Dataset query timeout and concurrency budgets must be positive.")

# Deployments set their own path so the admin is not at a guessable URL.
ADMIN_URL_PATH = os.environ.get("DJANGO_ADMIN_PATH", "admin").strip("/") + "/"

ALLOWED_HOSTS = [
    h.strip()
    for h in os.environ.get(
        "DJANGO_ALLOWED_HOSTS",
        "api.overmindlab.ai,localhost,127.0.0.1,0.0.0.0,::1,[::1]",
    ).split(",")
    if h.strip()
]
# Browser `localhost` on macOS often hits the API over IPv6; curl/Host is `[::1]`.

INSTALLED_APPS = [
    "django.contrib.postgres",
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "rest_framework",
    "corsheaders",
    "django_filters",
    "drf_spectacular",
    "django_celery_beat",
    "storages",
    "overbae",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "overbae.api.compression.CompressionMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "corsheaders.middleware.CorsMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "overbae.core.telemetry.RequestTelemetry",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

TESTING = "test" in sys.argv or "PYTEST_VERSION" in os.environ

if not DEBUG and not TESTING and not os.environ.get("FIELD_ENCRYPTION_KEY"):
    logger.warning("FIELD_ENCRYPTION_KEY must be configured when DJANGO_DEBUG is disabled.")


def show_debug_toolbar(request):
    # OrbStack/Docker: REMOTE_ADDR is the gateway, not 127.0.0.1 — IP checks miss.
    # Use settings.DEBUG (not this module's DEBUG) so pytest stays dark.
    from django.conf import settings as dj_settings

    if not dj_settings.DEBUG:
        return False
    # DJDT on every JSON poll saturates Django's one thread-sensitive ASGI
    # executor; the React app never renders the toolbar anyway.
    path = request.path
    return path != "/health" and not path.startswith("/api/")


if DEBUG and not TESTING:
    INSTALLED_APPS = [*INSTALLED_APPS, "debug_toolbar"]
    # The toolbar edits the HTML, so it sits inside compression.
    after = MIDDLEWARE.index("overbae.api.compression.CompressionMiddleware") + 1
    MIDDLEWARE = [
        *MIDDLEWARE[:after],
        "debug_toolbar.middleware.DebugToolbarMiddleware",
        *MIDDLEWARE[after:],
    ]
    INTERNAL_IPS = ["127.0.0.1", "::1"]
    DEBUG_TOOLBAR_CONFIG = {
        "SHOW_TOOLBAR_CALLBACK": "overbae.settings.show_debug_toolbar",
        "UPDATE_ON_FETCH": True,
        "SQL_WARNING_THRESHOLD": 100,
        "RESULTS_CACHE_SIZE": 50,
    }

CORS_ALLOW_ALL_ORIGINS = DEBUG
CORS_ALLOW_HEADERS = (*default_headers, "x-project-id")

CORS_ALLOWED_ORIGINS = [
    o.strip()
    for o in os.environ.get(
        "DJANGO_CORS_ALLOWED_ORIGINS",
        "https://console.overmindlab.ai,https://overmindlab.ai,https://www.overmindlab.ai",
    ).split(",")
    if o.strip()
]

# Not CORS-safelisted, so without this the browser hides it from JS and dataset
# exports lose their server-assigned "<name>@<sha>.jsonl" filename.
CORS_EXPOSE_HEADERS = ["Content-Disposition"]

ROOT_URLCONF = "overbae.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "overbae.wsgi.application"
ASGI_DATABASE_POOL_SIZE = int(os.environ.get("ASGI_DATABASE_POOL_SIZE", 8))

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": os.environ.get("POSTGRES_DB", "overbae"),
        "USER": os.environ.get("POSTGRES_USER", "overbae"),
        "PASSWORD": os.environ.get("POSTGRES_PASSWORD", "overbae"),
        "HOST": os.environ.get("POSTGRES_HOST", "postgres"),
        "PORT": os.environ.get("POSTGRES_PORT", "5432"),
        "CONN_MAX_AGE": 0,
        "OPTIONS": {
            "connect_timeout": 10,
            **({"sslmode": "require"} if not DEBUG else {}),
        },
    }
}

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "static"

MEDIA_URL = "media/"
# Must be a real local path: dataset Parquet files live under it. On ECS this is
# /data/media on the EFS volume.
MEDIA_ROOT = Path(os.environ.get("MEDIA_ROOT", BASE_DIR / "media"))

DATA_ROOT = Path(os.environ.get("DATA_ROOT", BASE_DIR / "data"))
TMPDIR = os.environ.get("TMPDIR", str(DATA_ROOT / "tmp"))

# Read-only containers need an explicitly mounted writable scratch directory.
import tempfile  # noqa: E402 — intentional late import

os.makedirs(TMPDIR, exist_ok=True)
tempfile.tempdir = TMPDIR
os.environ.setdefault("TMPDIR", TMPDIR)

# FileField storage is local (MEDIA_ROOT / EFS) unless a bucket env is set.
# Dataset files already bypass Django storage and write to MEDIA_ROOT.
AWS_REGION = os.environ.get("AWS_REGION", "eu-west-1")
_AWS_PROFILE = os.environ.get("AWS_PROFILE", "")
_S3_BUCKET = os.environ.get("AWS_STORAGE_BUCKET_NAME", "")
_S3_STATIC_BUCKET = os.environ.get("AWS_STATIC_BUCKET_NAME", "")
# Hosted ECS does not inject this. DEBUG is false there, collectstatic is
# swallowed, and /static/ is not served, so admin/swagger CSS comes from the CDN.
_HOSTED_STATIC_CDN = "static.overmindlab.ai"
_S3_CUSTOM_DOMAIN = os.environ.get("AWS_S3_CUSTOM_DOMAIN", _HOSTED_STATIC_CDN)
_AWS_PROFILE_OPT = {"session_profile": _AWS_PROFILE} if _AWS_PROFILE else {}


def _file_storages(
    *,
    media_root: Path,
    media_url: str,
    region: str,
    s3_bucket: str = "",
    s3_static_bucket: str = "",
    s3_custom_domain: str = "",
    aws_profile_opt: dict | None = None,
) -> dict:
    profile = aws_profile_opt or {}
    storages = {
        "default": {
            "BACKEND": "django.core.files.storage.FileSystemStorage",
            "OPTIONS": {"location": str(media_root), "base_url": media_url},
        },
        "staticfiles": {
            "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage",
        },
    }
    # django-storages rejects session_profile together with Django's
    # AWS_ACCESS_KEY_ID (always set for the finetuning archive). Null the keys
    # so a profile wins; without a profile the keys from settings still apply.
    s3_auth = {**profile, "access_key": None, "secret_key": None} if profile else {}
    if s3_bucket:
        storages["default"] = {
            "BACKEND": "storages.backends.s3boto3.S3Boto3Storage",
            "OPTIONS": {
                "bucket_name": s3_bucket,
                "region_name": region,
                "default_acl": None,
                "querystring_auth": True,
                "querystring_expire": 3600,
                "file_overwrite": False,
                **s3_auth,
            },
        }
    if s3_static_bucket:
        storages["staticfiles"] = {
            "BACKEND": "storages.backends.s3boto3.S3StaticStorage",
            "OPTIONS": {
                "bucket_name": s3_static_bucket,
                "region_name": region,
                "default_acl": None,
                "querystring_auth": False,
                "file_overwrite": True,
                **({"custom_domain": s3_custom_domain} if s3_custom_domain else {}),
                **s3_auth,
            },
        }
    return storages


STORAGES = _file_storages(
    media_root=MEDIA_ROOT,
    media_url=MEDIA_URL,
    region=AWS_REGION,
    s3_bucket=_S3_BUCKET,
    s3_static_bucket=_S3_STATIC_BUCKET,
    s3_custom_domain=_S3_CUSTOM_DOMAIN,
    aws_profile_opt=_AWS_PROFILE_OPT,
)

# Keep STATIC_URL local under DEBUG so DJDT / admin CSS resolve (CDN has no debug_toolbar).
if not DEBUG:
    if _S3_CUSTOM_DOMAIN:
        STATIC_URL = f"https://{_S3_CUSTOM_DOMAIN}/"
    elif _S3_STATIC_BUCKET:
        STATIC_URL = f"https://{_S3_STATIC_BUCKET}.s3.{AWS_REGION}.amazonaws.com/"

# None disables the 2.5 MB body cap, which would reject large dataset/fix
# payloads before any handler runs; the API layer still applies its own limits.
# FILE_UPLOAD_MAX_MEMORY_SIZE stays at its default on purpose — it is the
# spill-to-disk threshold, not a cap, so bigger files stream to disk.
DATA_UPLOAD_MAX_MEMORY_SIZE = None

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

FRONTEND_URL = os.environ.get("FRONTEND_URL", "http://localhost:5173")
MCP_SERVER_URL = os.environ.get("MCP_SERVER_URL", "http://localhost:8000/api/mcp/" if DEBUG else "")
OPENAI_APPS_CHALLENGE = os.environ.get("OPENAI_APPS_CHALLENGE", "")

# A trace with no root span is "live" until it has been quiet this long, then
# "interrupted" — the root ends last, so a killed run never exports one.
TRACE_SETTLE_SECONDS = int(os.environ.get("TRACE_SETTLE_SECONDS", "600"))

STRIPE_SECRET_KEY = os.environ.get("STRIPE_SECRET_KEY")
STRIPE_WEBHOOK_SECRET = os.environ.get("STRIPE_WEBHOOK_SECRET")
# One-time price of a single Overmind Credit ($0.01); top-up quantity = credits bought.
STRIPE_CREDIT_PRICE_ID = os.environ.get("STRIPE_CREDIT_PRICE_ID")

# Existing bearer token for /api/internal/overwatch/* (legacy name); blank disables endpoints.
SALES_DASHBOARD_TOKEN = os.environ.get("SALES_DASHBOARD_TOKEN", "")
# Bearer token for the collector's span projection. Blank disables the route.
OTEL_PROJECTION_TOKEN = os.environ.get("OTEL_PROJECTION_TOKEN", "")
# Base URL of the OTel collector ConnectRPC server. Blank uses Postgres Span rows only.
OTEL_URL = os.environ.get("OTEL_URL", "").strip().rstrip("/")

AUTH_USER_MODEL = "overbae.User"

REST_FRAMEWORK = {
    "EXCEPTION_HANDLER": "overbae.api.exception_handler.api_exception_handler",
    "DEFAULT_PAGINATION_CLASS": "overbae.api.config.PageNumberPagination",
    "PAGE_SIZE": 25,
    "DEFAULT_PERMISSION_CLASSES": [
        "rest_framework.permissions.IsAuthenticated",
    ],
    # Throttles key on the client address. Behind a load balancer the count of
    # trusted proxies decides which X-Forwarded-For hop that is; unset, DRF trusts
    # the whole header.
    "NUM_PROXIES": int(os.environ["NUM_PROXIES"]) if os.environ.get("NUM_PROXIES") else None,
    "DEFAULT_RENDERER_CLASSES": [
        "rest_framework.renderers.JSONRenderer",
        "rest_framework.renderers.BrowsableAPIRenderer",
    ],
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "overbae.auth.ClerkAuthentication",
        "overbae.api.authentication.APITokenBackend",
        "overbae.api.authentication.GuestJWTAuthentication",
        "rest_framework.authentication.SessionAuthentication",
    ],
    "DEFAULT_FILTER_BACKENDS": [
        "django_filters.rest_framework.DjangoFilterBackend",
        "rest_framework.filters.SearchFilter",
        "rest_framework.filters.OrderingFilter",
    ],
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
}

SIMPLE_JWT = {
    "ACCESS_TOKEN_LIFETIME": timedelta(days=1),
    "REFRESH_TOKEN_LIFETIME": timedelta(days=7),
    "ROTATE_REFRESH_TOKENS": True,
    "BLACKLIST_AFTER_ROTATION": False,
    "AUTH_HEADER_TYPES": ("Bearer",),
}

SPECTACULAR_SETTINGS = {
    "TITLE": "Overbae API",
    "DESCRIPTION": "Backend API for the Overclaw / Overmind platform.",
    "VERSION": "2.0.0",
    "SERVE_INCLUDE_SCHEMA": False,
    "COMPONENT_SPLIT_REQUEST": True,
    "SCHEMA_PATH_PREFIX": r"/api/",
    "ENUM_NAME_OVERRIDES": {
        "BackendEnum": [("modal", "modal")],
        "CellStateEnum": "overbae.models.datasets.Cell.State",
        # Lane provenance shares the field name with finetuning evidence; pinned so
        # neither enum is hash-renamed in the generated client.
        "ProvenanceEnum": [("measured", "measured"), ("lab_claimed", "lab_claimed")],
        "CapabilityProposalMethodEnum": [
            ("source", "source"),
            ("name", "name"),
            ("capability_card", "capability_card"),
        ],
        "CapabilityStatusEnum": "overbae.models.capabilities.Capability.Status",
        "SpanTypeEnum": "overbae.models.traces.Span.SpanType",
        "FinetuningJobStatusEnum": "overbae.models.finetuning.FinetuningJob.Status",
        "SignOnMethodEnum": "overbae.models.iam.SignOnMethod",
        "FeedbackKindEnum": "overbae.models.feedback.Feedback.Kind",
        "FeedbackAreaEnum": "overbae.models.feedback.Feedback.Area",
        "PublicModelCategoryEnum": [("open-weight", "open-weight"), ("frontier", "frontier")],
        "ModelRefProviderEnum": "overbae.models.innermind.ModelRef.Provider",
        # EvalRun.Status is absent on purpose: its members match another status
        # enum and it reuses that component.
        "EvalRunModeEnum": "overbae.models.innermind.EvalRun.Mode",
        "EvalMatrixTypeEnum": "overbae.models.innermind.EvalMatrix.Type",
        "EvalRunRowStateEnum": "overbae.models.innermind.EvalRunRow.State",
        "EvalScoreSourceTypeEnum": "overbae.models.innermind.EvalScore.SourceType",
        "DatasetSourceKindEnum": "overbae.models.datasets.Dataset.SourceKind",
        "ExperimentTriggerKindEnum": "overbae.models.research.ResearchExperimentTrigger.Kind",
    },
    "APPEND_COMPONENTS": {
        "securitySchemes": {
            "ApiKeyAuth": {
                "type": "apiKey",
                "in": "header",
                "name": "X-Api-Key",
                "description": "API key authentication.",
            },
            "BearerAuth": {
                "type": "http",
                "scheme": "bearer",
                "bearerFormat": "JWT",
            },
        }
    },
    "SECURITY": [{"ApiKeyAuth": []}, {"BearerAuth": []}],
}

# db 1, kept off the Celery broker's db 0. Backs the model-catalog and grounding
# caches and the scoring locks.
CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.redis.RedisCache",
        "LOCATION": os.environ.get("CACHE_URL", "redis://redis:6379/1"),
    }
}

CELERY_BROKER_URL = os.environ.get("CELERY_BROKER_URL", "redis://redis:6379/0")
CELERY_RESULT_BACKEND = os.environ.get("CELERY_RESULT_BACKEND", CELERY_BROKER_URL)
# Redis hands a message unacknowledged this long to another worker. Late-ack tasks
# hold theirs for their whole run, so this must exceed every such time limit.
CELERY_BROKER_TRANSPORT_OPTIONS = {"visibility_timeout": 2 * 60 * 60}
CELERY_TASK_SERIALIZER = "json"
CELERY_RESULT_SERIALIZER = "json"
CELERY_ACCEPT_CONTENT = ["json"]
CELERY_TIMEZONE = "UTC"

# Workers are resource profiles, queues are fairness classes. Only prefork
# enforces time_limit and revoke(terminate=True), so every time-limited task
# routes to a prefork lane; test_celery_topology asserts it. io_traces has its own
# worker so trace scoring cannot occupy preparation and serving slots. Landing
# has its own process pool: fair scheduling cannot preempt six occupied bulk slots.
CELERY_TASK_DEFAULT_QUEUE = "control"

# Enabled explicitly on the hosted control worker; local development is offline.
QUEUE_METRICS_ENABLED = os.environ.get("QUEUE_METRICS_ENABLED", "0") == "1"
QUEUE_METRICS_CLUSTER = os.environ.get("QUEUE_METRICS_CLUSTER", "")

# Admission is a provider-spend/concurrency budget, independent of sample count.
EVAL_MAX_IN_FLIGHT = int(os.environ.get("EVAL_MAX_IN_FLIGHT", "12"))
EVAL_MAX_IN_FLIGHT_PER_PROJECT = int(os.environ.get("EVAL_MAX_IN_FLIGHT_PER_PROJECT", "4"))
EVAL_MAX_IN_FLIGHT_PER_RUN = int(os.environ.get("EVAL_MAX_IN_FLIGHT_PER_RUN", "2"))
DATASET_IMPORT_MAX_QUEUE_SECONDS = int(os.environ.get("DATASET_IMPORT_MAX_QUEUE_SECONDS", "0"))
LIVE_SCORING_MAX_IN_FLIGHT = int(os.environ.get("LIVE_SCORING_MAX_IN_FLIGHT", "16"))
LIVE_SCORING_MAX_PER_PROJECT = int(os.environ.get("LIVE_SCORING_MAX_PER_PROJECT", "2"))

CELERY_TASK_ROUTES = {
    "overbae.tasks.platform_graph.project_changes": {"queue": "io"},
    "overbae.tasks.slack.deliver_notifications": {"queue": "io"},
    "overbae.tasks.datasets.check_pipeline_runtime": {"queue": "interactive"},
    "overbae.tasks.datasets.refresh_pipeline_bindings": {"queue": "batch"},
    "overbae.tasks.training_experiments.prepare_experiment": {"queue": "batch"},
    "overbae.tasks.training_agent.send_controls": {"queue": "io"},
    "overbae.tasks.training_agent.review_check": {"queue": "interactive"},
    "overbae.tasks.training_campaigns.reconcile": {"queue": "io"},
    "overbae.tasks.finetuning_reconciler.reconcile_finetuning_jobs": {"queue": "io"},
    "overbae.tasks.training_campaigns.advance": {"queue": "batch"},
    "overbae.tasks.data_exploration.run": {"queue": "batch"},
    "overbae.tasks.data_partitions.build_plan": {"queue": "batch"},
    "overbae.tasks.decision_performance.measure": {"queue": "batch"},
    "overbae.tasks.native_evaluation.advance_plan": {"queue": "batch"},
    "overbae.tasks.native_evaluation.refresh_monitor": {"queue": "batch"},
    "overbae.tasks.training_preparation.inspect_preparation": {"queue": "io"},
    # A streamed model reply holds a worker slot for its whole length, so steps have their
    # own queue. The reconciler only reads and enqueues: it must run when that queue is full.
    "overbae.tasks.assistant.resume_lost_turns": {"queue": "control"},
    "overbae.tasks.assistant.run_turn": {"queue": "assistant"},
    "overbae.tasks.assistant.stop_kernel": {"queue": "assistant"},
    "overbae.tasks.assistant.forget_workspace_data": {"queue": "assistant"},
    "overbae.tasks.assistant.remove_workspace": {"queue": "assistant"},
    "overbae.tasks.assistant.bill_workspaces": {"queue": "assistant"},
    "overbae.tasks.billing.price_generation": {"queue": "io"},
    "overbae.tasks.billing.collect_container_meters": {"queue": "io"},
    "overbae.tasks.billing.check_provider_bills": {"queue": "io"},
    "overbae.tasks.assistant.sweep_idle_workspaces": {"queue": "assistant"},
    "overbae.tasks.agents.dispatch": {"queue": "control"},
    "overbae.tasks.agents.export_traces": {"queue": "io"},
    "overbae.tasks.agents.scan": {"queue": "io"},
    "overbae.tasks.research.dispatch_wakes": {"queue": "control"},
    "overbae.tasks.research.fire_triggers": {"queue": "control"},
    "overbae.tasks.research.settle_stop": {"queue": "control"},
    "overbae.tasks.research.advance": {"queue": "control"},
    "overbae.tasks.research.advance_flow": {"queue": "interactive"},
    "overbae.tasks.research.qualify": {"queue": "batch"},
    "overbae.tasks.research.reconcile": {"queue": "batch"},
    "overbae.tasks.research.predict_row": {"queue": "batch"},
    "overbae.tasks.research.execute_component": {"queue": "batch"},
    "overbae.tasks.innermind.generate_row": {"queue": "batch"},
    "overbae.tasks.innermind.score_eval_run": {"queue": "batch"},
    # Model warm-up blocks for minutes; control stays free for reconcilers and metrics.
    "overbae.tasks.innermind.run_eval_run": {"queue": "io"},
    "overbae.tasks.datasets.land": {"queue": "landing"},
    "overbae.tasks.datasets.execute_pipeline": {"queue": "interactive"},
    "overbae.tasks.connector_sync.sync_connector_chunk": {"queue": "batch"},
    "overbae.tasks.model_deployment.advance_model_deployment": {"queue": "io"},
    "overbae.tasks.dedicated_deployment.advance_dedicated_deployment": {"queue": "io"},
    "overbae.tasks.inference_requests.inspect_inference_request": {"queue": "io"},
    "overbae.tasks.inference_requests.collect_operation_progress": {"queue": "io"},
    "overbae.tasks.connector_sync.poll_connectors": {"queue": "io"},
    "overbae.tasks.connector_sync.sweep_abandoned_drafts": {"queue": "io"},
    "overbae.tasks.capability_rebind.rebind_unbound_spans": {"queue": "io"},
    "overbae.tasks.innermind.dispatch_live_scoring": {"queue": "control"},
    "overbae.tasks.innermind.execute_live_scoring": {"queue": "io_traces"},
    "overbae.tasks.innermind.score_spans": {"queue": "io_traces"},
    "overbae.tasks.innermind.sweep_unscored_spans": {"queue": "io_traces"},
    "overbae.tasks.innermind.score_trajectories": {"queue": "io_traces"},
}

CELERY_BEAT_SCHEDULE = {
    "project-platform-graph-changes": {
        "task": "overbae.tasks.platform_graph.project_changes",
        "schedule": 10.0,
        "options": {"expires": 9.0},
    },
    "slack-notifications": {
        "task": "overbae.tasks.slack.deliver_notifications",
        "schedule": 30.0,
        "options": {"expires": 25.0},
    },
    "workshop-bindings": {
        "task": "overbae.tasks.datasets.refresh_pipeline_bindings",
        "schedule": 30.0,
        "options": {"expires": 25.0},
    },
    "workshop-runtime-health": {
        "task": "overbae.tasks.datasets.check_pipeline_runtime",
        "schedule": 15.0,
        "options": {"expires": 14.0},
    },
    "reconcile-dataset-imports": {
        "task": "overbae.tasks.datasets.reconcile_imports",
        "schedule": 30.0,
        "options": {"expires": 25.0},
    },
    "dispatch-evaluation-generation": {
        "task": "overbae.tasks.innermind.dispatch_generation",
        "schedule": 30.0,
        "options": {"expires": 25.0},
    },
    "queue-capacity-metrics": {
        "task": "overbae.tasks.queue_metrics.publish",
        "schedule": 60.0,
        "options": {"expires": 55.0},
    },
    "inference-request-reconcile": {
        "task": "overbae.tasks.inference_requests.reconcile_inference_requests",
        "schedule": 15.0,
    },
    "training-experiment-preparation": {
        "task": "overbae.tasks.training_experiments.reconcile",
        "schedule": 30.0,
    },
    "data-exploration-reconcile": {
        "task": "overbae.tasks.data_exploration.reconcile",
        "schedule": 30.0,
    },
    "data-partition-reconciliation": {
        "task": "overbae.tasks.data_partitions.reconcile",
        "schedule": 60.0,
    },
    "decision-performance-reconcile": {
        "task": "overbae.tasks.decision_performance.reconcile",
        "schedule": 60.0,
    },
    "native-evaluation-reconciliation": {
        "task": "overbae.tasks.native_evaluation.reconcile",
        "schedule": 30.0,
    },
    "training-preparation": {
        "task": "overbae.tasks.training_preparation.reconcile",
        "schedule": 15.0,
    },
    # Plans the next run of a training campaign once its newest run has ended.
    "reconcile-training-campaigns": {
        "task": "overbae.tasks.training_campaigns.reconcile",
        "schedule": 60.0,
        "options": {"expires": 55.0},
    },
    # Observe remote training independently of its submitting worker.
    "reconcile-finetuning-jobs": {
        "task": "overbae.tasks.finetuning_reconciler.reconcile_finetuning_jobs",
        "schedule": 15.0,
    },
    # Hands a silent scorer to a new worker, resends a lost run start and fails stalled runs.
    "reap-stalled-eval-runs": {
        "task": "overbae.tasks.innermind.reap_stalled_runs",
        "schedule": 300.0,
    },
    # Reaps notebook runs orphaned by a killed worker.
    "reap-stuck-dataset-runs": {
        "task": "overbae.tasks.datasets.reap_stuck_runs",
        "schedule": 60.0,
        "options": {"expires": 55.0},
    },
    "cleanup-dataset-uploads": {
        "task": "overbae.tasks.cleanup_tmp.cleanup_uploads",
        "schedule": 21600.0,
    },
    "cleanup-data-tmp": {
        "task": "overbae.tasks.cleanup_tmp.cleanup_data_tmp",
        "schedule": 21600.0,
    },
    "prune-modal-sft-volume": {
        "task": "overbae.tasks.cleanup_modal.prune_modal_sft_volume",
        "schedule": 86400.0,
    },
    "sweep-guest-workspaces": {
        "task": "overbae.tasks.guest_cleanup.sweep_guest_workspaces",
        "schedule": 86400.0,
    },
    # Modal containers report every minute; each collection charges what they reported.
    "collect-container-meters": {
        "task": "overbae.tasks.billing.collect_container_meters",
        "schedule": 60.0,
        "options": {"expires": 55.0},
    },
    # Read-only: alerts when the ledger and the providers' bills differ by more than 2%.
    "check-provider-bills": {
        "task": "overbae.tasks.billing.check_provider_bills",
        "schedule": 86400.0,
    },
    "bill-workspaces": {
        "task": "overbae.tasks.assistant.bill_workspaces",
        "schedule": 900.0,
    },
    "sweep-idle-workspaces": {
        "task": "overbae.tasks.assistant.sweep_idle_workspaces",
        "schedule": 86400.0,
    },
    "reconcile-deployments": {
        "task": "overbae.tasks.inference_controller.reconcile_deployments",
        "schedule": 15.0,
    },
    "agent-wakes": {"task": "overbae.tasks.agents.dispatch", "schedule": 10.0},
    "agent-traces": {"task": "overbae.tasks.agents.export_traces", "schedule": 10.0},
    "agent-triggers": {"task": "overbae.tasks.agents.scan", "schedule": 30.0},
    "research-assignments": {
        "task": "overbae.tasks.research.reconcile",
        "schedule": 5.0,
        "options": {"expire_seconds": 5},
    },
    "resume-lost-assistant-turns": {
        "task": "overbae.tasks.assistant.resume_lost_turns",
        "schedule": 60.0,
        "options": {"expires": 55.0},
    },
    # Re-drives spans still waiting for an ancestor, stale claims and lost enqueues.
    "admit-live-scoring": {
        "task": "overbae.tasks.innermind.dispatch_live_scoring",
        "schedule": 15.0,
        "options": {"expires": 14.0},
    },
    "sweep-unscored-spans": {
        "task": "overbae.tasks.innermind.sweep_unscored_spans",
        "schedule": 120.0,
        "options": {"expires": 110.0},
    },
    "score-trajectories": {
        "task": "overbae.tasks.innermind.score_trajectories",
        "schedule": 300.0,
        "options": {"expires": 290.0},
    },
    # This cadence is only the outer tick: per-credential pacing and backoff are
    # gated by ConnectorCredential.next_poll_at. Kept at 60s so the fastest
    # user-configurable poll_interval_seconds preset (1 min) is meaningful.
    "poll-connectors": {
        "task": "overbae.tasks.connector_sync.poll_connectors",
        "schedule": 60.0,
    },
    "sweep-connector-drafts": {
        "task": "overbae.tasks.connector_sync.sweep_abandoned_drafts",
        "schedule": 3600.0,
    },
}

OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY", "")
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
OPENROUTER_API_KEY = os.environ.get("OPENROUTER_API_KEY", "")
# Chat-completions proxy only. Judges, evals and scoring ignore this and keep
# using OPENROUTER_API_KEY. "1" lists frontier models and forwards them upstream.
OPENROUTER_PROXY_ENABLED = os.environ.get("OPENROUTER_PROXY_ENABLED", "0") == "1"

# Feedback-channel incoming webhook; blank disables the notification.
SLACK_FEEDBACK_WEBHOOK_URL = os.environ.get("SLACK_FEEDBACK_WEBHOOK_URL", "")
# Overwatch base URL for links in feedback messages; blank leaves the link out.
OVERWATCH_URL = os.environ.get("OVERWATCH_URL", "")
# Dedicated read-only analytics service credential, never shared with the dashboard.
OVERWATCH_SERVICE_TOKEN = os.environ.get("OVERWATCH_SERVICE_TOKEN", "")

# Blank disables Clerk; self-hosted Console uses /api/auth/local/ instead.
# API keys and guest sessions still authenticate either way.
CLERK_API_SECRET_KEY = os.environ.get("CLERK_API_SECRET_KEY", "")
CLERK_AUTHORIZED_PARTIES = os.environ.get(
    "CLERK_AUTHORIZED_PARTIES", "http://localhost:5173"
).split(",")

# MCP analytics. The Console's public PostHog ingest token is the default only on
# hosted deployments (Clerk, not DEBUG); an empty variable disables it.
POSTHOG_PROJECT_TOKEN = (
    ""
    if TESTING
    else os.environ.get(
        "POSTHOG_PROJECT_TOKEN",
        "phc_XrIVhixaz5sOqrdzpRwwqlvKXilmcy3PWPgdk0pemZa"
        if CLERK_API_SECRET_KEY and not DEBUG
        else "",
    )
)
POSTHOG_HOST = os.environ.get("POSTHOG_HOST", "https://eu.i.posthog.com")
# Optional read-only access used by the internal Overwatch product insights view.
POSTHOG_PERSONAL_API_KEY = os.environ.get("POSTHOG_PERSONAL_API_KEY", "")
POSTHOG_PROJECT_ID = os.environ.get("POSTHOG_PROJECT_ID", "")
POSTHOG_API_HOST = os.environ.get(
    "POSTHOG_API_HOST", POSTHOG_HOST.replace(".i.posthog.com", ".posthog.com")
).rstrip("/")

# TLS terminates at the Fly proxy, which forwards X-Forwarded-Proto: trusting it
# is how Django sees a client's HTTPS behind plain HTTP on the machine.
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")

# The proxy already redirects (fly.toml: force_https = true). True here would
# make redirect loops behind it.
SECURE_SSL_REDIRECT = False

if not DEBUG:
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True

    SECURE_HSTS_SECONDS = 31_536_000  # 1 year
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True
    SECURE_HSTS_PRELOAD = True

SECURE_CONTENT_TYPE_NOSNIFF = True

SECURE_REFERRER_POLICY = "strict-origin-when-cross-origin"

X_FRAME_OPTIONS = "DENY"

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "verbose": {
            "format": "{levelname} {asctime} {name} {funcName} {lineno:d} {message}",
            "style": "{",
        },
        "json": {
            "()": "pythonjsonlogger.json.JsonFormatter",
            "format": "%(levelname)s %(asctime)s %(message)s %(name)s %(module)s  %(funcName)s %(lineno)d",
        },
    },
    "filters": {
        "telemetry": {"()": "overbae.core.telemetry.LogContext"},
        "skip_health": {
            "()": "django.utils.log.CallbackFilter",
            "callback": lambda record: "GET /health" not in record.getMessage(),
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "verbose" if DEBUG else "json",
            "filters": ["telemetry"],
        },
        "newrelic_errors": {
            "class": "overbae.core.telemetry.NewRelicErrors",
            "level": "ERROR",
        },
    },
    "root": {
        "handlers": ["console"],
        "level": "WARNING",
    },
    "loggers": {
        "django": {
            "handlers": ["console"],
            "level": os.environ.get("DJANGO_LOG_LEVEL", "INFO"),
            "propagate": False,
        },
        "django.security": {
            "handlers": ["console"],
            "level": "ERROR",
            "propagate": False,
        },
        "django.server": {
            "handlers": ["console"],
            "level": "INFO",
            "filters": ["skip_health"],
            "propagate": False,
        },
        "overbae": {
            "handlers": ["console", "newrelic_errors"],
            "level": os.environ.get("OVERBAE_LOG_LEVEL", "INFO"),
            "propagate": False,
        },
        "uvicorn": {
            "handlers": ["console"],
            "level": "INFO",
            "propagate": False,
        },
        "uvicorn.access": {
            "handlers": ["console"],
            "level": "INFO",
            "filters": ["skip_health"],
            "propagate": False,
        },
    },
}

HF_TOKEN = os.environ.get("HF_TOKEN", "")

# Durable home for a fine-tune's checkpoint.zip / job_logs.txt / metrics.json.
# The names match Modal's overmind-inference secret. These static keys go
# straight to boto3.client() in finetuning_checkpoints. FileField media storage
# is local unless AWS_STORAGE_BUCKET_NAME is set.
AWS_BUCKET_NAME = os.environ.get("AWS_BUCKET_NAME", "")
AWS_ACCESS_KEY_ID = os.environ.get("AWS_ACCESS_KEY_ID", "")
AWS_SECRET_ACCESS_KEY = os.environ.get("AWS_SECRET_ACCESS_KEY", "")

FINETUNING_BACKEND = os.environ.get("FINETUNING_BACKEND", "modal")

# Must be `modal deploy`-ed before FINETUNING_BACKEND=modal can submit jobs.

if FINETUNING_BACKEND != "modal":
    raise ImproperlyConfigured("FINETUNING_BACKEND must be modal")

# The InferenceAPIServer ASGI endpoint, printed by `modal deploy`.
INFERENCE_API_URL: str = os.environ.get("INFERENCE_API_URL", "")
# Must match INFERENCE_API_KEY in the Modal overmind-inference secret.
INFERENCE_API_KEY: str = os.environ.get("INFERENCE_API_KEY", "")

SANDBOX_URL = os.environ.get("SANDBOX_URL", "").rstrip("/")
SANDBOX_TOKEN = os.environ.get("SANDBOX_TOKEN", "")
# Where the assistant runs Python: modal, or native (the sandbox service, one server) for
# installs that run offline.
WORKSPACE_PROVIDER = os.environ.get("WORKSPACE_PROVIDER", "modal")
# A Modal region name such as "eu": workspaces start there and fall back to any region
# when it has no room. Empty lets Modal place them.
MODAL_WORKSPACE_REGION = os.environ.get("MODAL_WORKSPACE_REGION", "")
# Overmind traces its own research agents into this project when set.
RESEARCH_TELEMETRY_API_KEY = os.environ.get("RESEARCH_TELEMETRY_API_KEY", "")
RESEARCH_TELEMETRY_API_URL = os.environ.get("RESEARCH_TELEMETRY_API_URL", "")
RESEARCH_TELEMETRY_PROJECT_ID = os.environ.get("RESEARCH_TELEMETRY_PROJECT_ID", "")
RESEARCH_TELEMETRY_CAPTURE_PAYLOADS = (
    os.environ.get("RESEARCH_TELEMETRY_CAPTURE_PAYLOADS", "0") == "1"
)
# Bytes of dataset versions the Workshop agent keeps on its sandbox disk.
WORKSHOP_CACHE_BYTES = max(0, int(os.environ.get("WORKSHOP_CACHE_BYTES", str(2 * 1024**3))))
# Research and Workshop agents run as Temporal workflows. TEMPORAL_API_KEY is set for
# Temporal Cloud, which also turns TLS on; a local dev server takes neither.
TEMPORAL_ADDRESS = os.environ.get("TEMPORAL_ADDRESS", "localhost:7233")
TEMPORAL_NAMESPACE = os.environ.get("TEMPORAL_NAMESPACE", "default")
TEMPORAL_API_KEY = os.environ.get("TEMPORAL_API_KEY", "")
# Where a research agent's executor runs: modal (a Modal Sandbox), or docker (the local
# engine at RESEARCH_DOCKER_SOCKET) for development.
RESEARCH_EXECUTOR = os.environ.get("RESEARCH_EXECUTOR", "modal")
RESEARCH_DOCKER_SOCKET = os.environ.get("RESEARCH_DOCKER_SOCKET", "/var/run/docker.sock")
# A docker executor's network, and its image: `make research-image` tags the local build.
RESEARCH_DOCKER_NETWORK = os.environ.get("RESEARCH_DOCKER_NETWORK", "host")
RESEARCH_DOCKER_IMAGE = os.environ.get("RESEARCH_DOCKER_IMAGE", "overmind-research:local")
# The internal research API as the executor reaches it, ending in /api/internal/research.
RESEARCH_CALLBACK_URL = os.environ.get("RESEARCH_CALLBACK_URL", "").rstrip("/")
if RESEARCH_EXECUTOR not in {"modal", "docker"}:
    raise ImproperlyConfigured("RESEARCH_EXECUTOR must be modal or docker.")
# Prompt tokens of one assistant reply above which the older conversation is summarized.
ASSISTANT_COMPACT_TOKENS = int(os.environ.get("ASSISTANT_COMPACT_TOKENS", "120000"))

_REQUIRED_KEYS = {
    "SANDBOX_URL": "the isolated Workshop sandbox",
    "SANDBOX_TOKEN": "the isolated Workshop sandbox",
    "OPENROUTER_API_KEY": "judges, evals, trace scoring and the Data Workshop",
    "MODAL_TOKEN_ID": "Modal training and serving workers",
    "MODAL_TOKEN_SECRET": "Modal training and serving workers",
    "INFERENCE_API_URL": "the Modal serving endpoint",
    "INFERENCE_API_KEY": "the Modal serving endpoint",
    "AWS_ACCESS_KEY_ID": "the fine-tuning checkpoint archive",
    "AWS_SECRET_ACCESS_KEY": "the fine-tuning checkpoint archive",
    "AWS_BUCKET_NAME": "the fine-tuning checkpoint archive",
    "HF_TOKEN": "gated Hugging Face base models",
}
if WORKSPACE_PROVIDER == "modal":
    _REQUIRED_KEYS["MODAL_ENVIRONMENT"] = "the assistant's Modal workspaces"
elif WORKSPACE_PROVIDER != "native":
    raise ImproperlyConfigured("WORKSPACE_PROVIDER must be modal or native.")
_missing_keys = [
    f"{name} ({purpose})"
    for name, purpose in _REQUIRED_KEYS.items()
    if not os.environ.get(name, "").strip()
]
if _missing_keys:
    raise ImproperlyConfigured(
        "Set these in .env before starting the API: "
        + "; ".join(_missing_keys)
        + ". .env.example describes each one."
    )

SLACK_CLIENT_ID = os.environ.get("SLACK_CLIENT_ID", "")
SLACK_CLIENT_SECRET = os.environ.get("SLACK_CLIENT_SECRET", "")
SLACK_REDIRECT_URI = os.environ.get("SLACK_REDIRECT_URI", "")
