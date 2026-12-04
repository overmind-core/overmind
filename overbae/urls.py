from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.urls import include, path
from drf_spectacular.views import (
    SpectacularAPIView,
    SpectacularRedocView,
    SpectacularSwaggerView,
)
from rest_framework.permissions import AllowAny
from rest_framework.routers import DefaultRouter

from overbae.api.activity import ActivityViewSet
from overbae.api.assistant import AssistantThreadViewSet
from overbae.api.auth_keys import APITokenCurrentView, APITokenDestroyView, APITokenListCreateView
from overbae.api.auth_registration import LocalSessionView, OnboardingView, UserMeView
from overbae.api.auth_token_views import PublicTokenObtainPairView, PublicTokenRefreshView
from overbae.api.billing import (
    BillingAccountView,
    BillingExperimentsView,
    BillingLedgerView,
    CreditTopUpConfirmView,
    CreditTopUpView,
    StripeWebhookView,
)
from overbae.api.capabilities import AgentGraphView, CapabilityViewSet
from overbae.api.completions import chat_completions, model_detail, models_list
from overbae.api.context_graph import ContextGraphViewSet, ContextSnapshotViewSet
from overbae.api.data_exploration import DataExplorationViewSet
from overbae.api.data_partitions import DataPartitionViewSet
from overbae.api.dataset_transfers import DatasetTransferViewSet
from overbae.api.datasets import DatasetViewSet
from overbae.api.decision import DecisionJobViewSet, DecisionModelListView
from overbae.api.decision_performance import DecisionPerformanceViewSet
from overbae.api.dedicated import (
    DedicatedDeploymentListView,
    DedicatedDeploymentView,
    DedicatedGpusView,
    DedicatedStopView,
)
from overbae.api.eval_views import (
    EvalMatrixViewSet,
    EvalRunRowViewSet,
    EvalRunViewSet,
    EvalScoreViewSet,
    EvalSetViewSet,
    ModelCatalogView,
)
from overbae.api.experiment_assets import ExperimentAssetViewSet
from overbae.api.guest import GuestClaimView, GuestStartView
from overbae.api.health import health_check
from overbae.api.inference_requests import (
    DeploymentInferenceView,
    InferenceRequestView,
    SystemOneView,
)
from overbae.api.mcp_connections import McpCallbackView, McpConnectionViewSet
from overbae.api.mcp_oauth import MCPConsentView
from overbae.api.native_evaluation import NativeEvaluationViewSet
from overbae.api.otel_projection import ProjectSpansView
from overbae.api.otlp import otlp_traces
from overbae.api.overwatch_agent import OverwatchQueryView
from overbae.api.public_models import PublicModelLibraryDetailView, PublicModelLibraryListView
from overbae.api.research import ResearchViewSet
from overbae.api.research_experiments import ResearchExperimentViewSet
from overbae.api.research_runtime import (
    EventProjectionView,
    MessageAcknowledgementView,
    NativeDispatchView,
    RuntimeBootstrapView,
    RuntimeHeartbeatView,
)
from overbae.api.robots import robots_txt
from overbae.api.signal_views import SignalEventViewSet, SignalSubscriptionViewSet
from overbae.api.slack import SlackCallbackView, SlackIntegrationViewSet
from overbae.api.sync import SyncView
from overbae.api.training_agent import TrainingAgentRunViewSet, TrainingExecutionViewSet
from overbae.api.training_campaigns import TrainingCampaignViewSet
from overbae.api.training_experiments import TrainingExperimentViewSet
from overbae.api.training_plans import TrainingPlanViewSet
from overbae.api.training_preparation import TrainingPreparationViewSet
from overbae.api.uploads import UploadViewSet
from overbae.api.views import (
    ConnectorCredentialViewSet,
    DeployedModelViewSet,
    FeedbackViewSet,
    FinetuningJobViewSet,
    ProjectInviteViewSet,
    ProjectMembershipViewSet,
    ProjectViewSet,
    SessionViewSet,
    SpanViewSet,
)
from overbae.api.workbench import (
    DatasetPipelineBindingViewSet,
    DatasetPipelinePackageViewSet,
    DatasetPipelineViewSet,
)
from overbae.api.workshop_agent import WorkshopTaskViewSet

router = DefaultRouter()
router.register(r"slack-integrations", SlackIntegrationViewSet, basename="slack-integration")
router.register(r"mcp-connections", McpConnectionViewSet, basename="mcp-connection")
router.register("assistant-threads", AssistantThreadViewSet, basename="assistant-thread")
router.register("research-assignments", ResearchViewSet, basename="research-assignment")
router.register("research-experiments", ResearchExperimentViewSet, basename="research-experiment")
router.register("experiment-assets", ExperimentAssetViewSet, basename="experiment-asset")
router.register("training-campaigns", TrainingCampaignViewSet, basename="training-campaign")
router.register("training-executions", TrainingExecutionViewSet, basename="training-execution")
router.register("training-agent-runs", TrainingAgentRunViewSet, basename="training-agent-run")
router.register("dataset-transfers", DatasetTransferViewSet, basename="dataset-transfer")
router.register(
    "dataset-pipeline-packages", DatasetPipelinePackageViewSet, basename="dataset-pipeline-package"
)
router.register("workshop-tasks", WorkshopTaskViewSet, basename="workshop-task")
router.register("dataset-pipelines", DatasetPipelineViewSet, basename="dataset-pipeline")
router.register(
    "dataset-pipeline-bindings", DatasetPipelineBindingViewSet, basename="dataset-pipeline-binding"
)
# Must precede ``projects`` so ``…/memberships`` is not captured as a project id.
router.register("data-explorations", DataExplorationViewSet, basename="data-exploration")
router.register(r"training-experiments", TrainingExperimentViewSet, basename="training-experiment")
router.register("context-graphs", ContextGraphViewSet, basename="context-graph")
router.register("context-snapshots", ContextSnapshotViewSet, basename="context-snapshot")
router.register(r"decision-jobs", DecisionJobViewSet, basename="decision-job")
router.register("training-plans", TrainingPlanViewSet, basename="training-plan")
router.register(
    r"decision-performance", DecisionPerformanceViewSet, basename="decision-performance"
)
router.register(r"native-evaluations", NativeEvaluationViewSet, basename="native-evaluation")
router.register(r"data-partitions", DataPartitionViewSet, basename="data-partition")
router.register(
    r"projects/(?P<project_id>[0-9a-f-]{36})/memberships",
    ProjectMembershipViewSet,
    basename="project-membership",
)
router.register(
    r"projects/(?P<project_id>[0-9a-f-]{36})/invites",
    ProjectInviteViewSet,
    basename="project-invite",
)
router.register(r"projects", ProjectViewSet, basename="project")
router.register(r"activity", ActivityViewSet, basename="activity")
router.register(r"capabilities", CapabilityViewSet, basename="capability")
router.register(r"datasets", DatasetViewSet, basename="dataset")
router.register(
    r"training-preparations", TrainingPreparationViewSet, basename="training-preparation"
)
router.register(r"uploads", UploadViewSet, basename="upload")
# Backed by the Span table: list returns root spans, retrieve returns every span
# sharing the trace_id. There is no separate /spans/.
router.register(r"traces", SpanViewSet, basename="trace")
# Traces grouped by the ``conversation.id`` span attribute.
router.register(r"sessions", SessionViewSet, basename="session")
router.register(r"feedback", FeedbackViewSet, basename="feedback")
router.register(
    r"connector-credentials", ConnectorCredentialViewSet, basename="connectorcredential"
)
router.register(r"finetuning-jobs", FinetuningJobViewSet, basename="finetuningjob")
router.register(r"deployed-models", DeployedModelViewSet, basename="deployedmodel")
router.register(r"eval-matrix", EvalMatrixViewSet, basename="evalmatrix")
router.register(r"eval-sets", EvalSetViewSet, basename="evalset")
router.register(r"eval-runs", EvalRunViewSet, basename="evalrun")
router.register(r"eval-run-rows", EvalRunRowViewSet, basename="evalrunrow")
router.register(r"eval-scores", EvalScoreViewSet, basename="evalscore")
router.register(r"signal-subscriptions", SignalSubscriptionViewSet, basename="signalsubscription")
router.register(r"signal-events", SignalEventViewSet, basename="signalevent")


urlpatterns = [
    path("api/internal/research/bootstrap/", RuntimeBootstrapView.as_view()),
    path("api/internal/research/heartbeat/", RuntimeHeartbeatView.as_view()),
    path("api/internal/research/messages/", MessageAcknowledgementView.as_view()),
    path("api/internal/research/tools/", NativeDispatchView.as_view()),
    path("api/internal/research/events/", EventProjectionView.as_view()),
    path("api/slack/callback/", SlackCallbackView.as_view(), name="slack-callback"),
    path("api/mcp-connections/callback/", McpCallbackView.as_view(), name="mcp-callback"),
]
# Register internal Overwatch metrics only when an admin token is configured.
if settings.SALES_DASHBOARD_TOKEN:
    from overbae.api.overwatch_dashboard import (
        ActivationView,
        FeedbackDetailView,
        FeedbackListView,
        OverviewView,
        ProductUsageView,
        UserActivityView,
        UsersView,
    )

    urlpatterns += [
        path("api/internal/overwatch/overview/", OverviewView.as_view(), name="overwatch-overview"),
        path(
            "api/internal/overwatch/activation/",
            ActivationView.as_view(),
            name="overwatch-activation",
        ),
        path(
            "api/internal/overwatch/product-usage/",
            ProductUsageView.as_view(),
            name="overwatch-product-usage",
        ),
        path("api/internal/overwatch/users/", UsersView.as_view(), name="overwatch-users"),
        path(
            "api/internal/overwatch/users/<int:pk>/",
            UserActivityView.as_view(),
            name="overwatch-user-activity",
        ),
        path(
            "api/internal/overwatch/feedback/",
            FeedbackListView.as_view(),
            name="overwatch-feedback",
        ),
        path(
            "api/internal/overwatch/feedback/<uuid:pk>/",
            FeedbackDetailView.as_view(),
            name="overwatch-feedback-detail",
        ),
    ]

urlpatterns += [
    path(
        "api/internal/overwatch/agent/query/",
        OverwatchQueryView.as_view(),
        name="overwatch-agent-query",
    ),
    path("api/decision-models/", DecisionModelListView.as_view(), name="decision-model-list"),
    path(
        "api/deployed-models/<uuid:deployment_id>/inference/",
        DeploymentInferenceView.as_view(),
        name="deployment-inference",
    ),
    path(
        "api/deployed-models/dedicated/",
        DedicatedDeploymentListView.as_view(),
        name="dedicated-deployment-list",
    ),
    path(
        "api/deployed-models/<uuid:deployment_id>/dedicated/gpus/",
        DedicatedGpusView.as_view(),
        name="dedicated-gpus",
    ),
    path(
        "api/deployed-models/<uuid:deployment_id>/dedicated/",
        DedicatedDeploymentView.as_view(),
        name="dedicated-deployment",
    ),
    path(
        "api/deployed-models/<uuid:deployment_id>/dedicated/stop/",
        DedicatedStopView.as_view(),
        name="dedicated-stop",
    ),
    path(
        "api/inference-requests/<uuid:request_id>/",
        InferenceRequestView.as_view(),
        name="inference-request",
    ),
    path("api/mcp-oauth/consent/", MCPConsentView.as_view(), name="mcp-oauth-consent"),
    path(settings.ADMIN_URL_PATH, admin.site.urls),
    path("health", health_check, name="health"),
    path("robots.txt", robots_txt, name="robots-txt"),
    # Public OTLP stays until the Fly collector is the Postgres build. The
    # collector projects into Span through the internal route below.
    path("api/v1/traces", otlp_traces, name="otlp-traces"),
    path("v1/traces", otlp_traces, name="otlp-traces-compat"),
    path("api/internal/otel/spans", ProjectSpansView.as_view(), name="otel-project-spans"),
    # OpenAI-compatible inference API
    path("api/v1/systemone", SystemOneView.as_view(), name="v1-systemone"),
    path("api/v1/chat/completions", chat_completions, name="v1-chat-completions"),
    path("api/v1/models", models_list, name="v1-models"),
    path("api/v1/models/<path:model_id>", model_detail, name="v1-model-detail"),
    path("api/", include(router.urls)),
    path("api/agent/", AgentGraphView.as_view(), name="agent-graph"),
    path("api/v1/sync", SyncView.as_view(), name="toml-sync"),
    path("api/models/catalog/", ModelCatalogView.as_view(), name="model-catalog"),
    # Unauthenticated: powers the marketing site's /library pages.
    path(
        "api/public/models/",
        PublicModelLibraryListView.as_view(),
        name="public-model-library-list",
    ),
    path(
        "api/public/models/<str:slug>/",
        PublicModelLibraryDetailView.as_view(),
        name="public-model-library-detail",
    ),
    path("api/auth/api-keys/", APITokenListCreateView.as_view(), name="api-keys-list-create"),
    path("api/auth/api-keys/current/", APITokenCurrentView.as_view(), name="api-keys-current"),
    path("api/auth/api-keys/<uuid:id>/", APITokenDestroyView.as_view(), name="api-keys-destroy"),
    path("api/auth/local/", LocalSessionView.as_view(), name="local-session"),
    path("api/auth/guest/", GuestStartView.as_view(), name="guest-start"),
    path("api/auth/guest/claim/", GuestClaimView.as_view(), name="guest-claim"),
    path("api/auth/me/", UserMeView.as_view(), name="user-me"),
    path("api/auth/onboarding/", OnboardingView.as_view(), name="user-onboarding"),
    path("api/auth/token/", PublicTokenObtainPairView.as_view(), name="token_obtain_pair"),
    path("api/auth/token/refresh/", PublicTokenRefreshView.as_view(), name="token_refresh"),
    path("api/billing/account/", BillingAccountView.as_view(), name="billing-account"),
    path("api/billing/ledger/", BillingLedgerView.as_view(), name="billing-ledger"),
    path("api/billing/experiments/", BillingExperimentsView.as_view(), name="billing-experiments"),
    path("api/billing/topup/", CreditTopUpView.as_view(), name="billing-topup"),
    path(
        "api/billing/topup/confirm/",
        CreditTopUpConfirmView.as_view(),
        name="billing-topup-confirm",
    ),
    path("api/billing/webhook/", StripeWebhookView.as_view(), name="billing-webhook"),
    path("api/schema/", SpectacularAPIView.as_view(permission_classes=[AllowAny]), name="schema"),
    path(
        "api/docs/",
        SpectacularSwaggerView.as_view(permission_classes=[AllowAny], url_name="schema"),
        name="swagger-ui",
    ),
    path(
        "api/redoc/",
        SpectacularRedocView.as_view(permission_classes=[AllowAny], url_name="schema"),
        name="redoc",
    ),
]

if settings.DEBUG:
    urlpatterns += static(settings.STATIC_URL, document_root=settings.STATIC_ROOT)
    if not getattr(settings, "TESTING", False):
        from debug_toolbar.toolbar import debug_toolbar_urls

        urlpatterns += debug_toolbar_urls()


def json_server_error(request, *args, **kwargs):
    """Errors outside DRF's dispatch (middleware, non-DRF views) still return JSON."""
    from django.http import JsonResponse

    return JsonResponse(
        {"detail": "The server hit an unexpected error.", "code": "internal_error"},
        status=500,
    )


handler500 = json_server_error
