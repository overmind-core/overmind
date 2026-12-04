from __future__ import annotations

import logging

import stripe
from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db.models import Case, F, Value, When
from django.db.models.functions import Concat, Replace, Substr, Upper
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import generics, status
from rest_framework import serializers as drf_serializers
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from overbae.api.config import PageNumberPagination
from overbae.api.ordering import TableOrderingFilter
from overbae.api.serializers import (
    BillingAccountSerializer,
    BillingTelemetrySerializer,
    CheckoutSessionResponseSerializer,
    CreditTopUpConfirmationSerializer,
    CreditTopUpConfirmRequestSerializer,
    CreditTopUpRequestSerializer,
)
from overbae.models import APIToken, BillingService, BillingTelemetry, Experiment
from overbae.services.billing_ledger import account_payload
from overbae.services.credit_purchases import (
    WEBHOOK_EVENTS,
    PurchaseUnavailable,
    SessionNotFound,
    configure_stripe,
    confirm_session,
    create_topup_session,
    grant_from_session,
)

logger = logging.getLogger(__name__)


def _stripe_failure() -> Response:
    # Stripe's error text names request ids and account settings; it stays in the log.
    return Response(
        {"detail": "Stripe did not answer. Try again."}, status=status.HTTP_502_BAD_GATEWAY
    )


class BillingAccountView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(summary="Get the credits account", responses={200: BillingAccountSerializer})
    def get(self, request):
        return Response(BillingAccountSerializer(account_payload(request.user)).data)


class BillingLedgerView(generics.ListAPIView):
    permission_classes = [IsAuthenticated]
    serializer_class = BillingTelemetrySerializer
    filter_backends = [TableOrderingFilter]
    ordering_aliases = {"service": "service_name"}
    ordering_fields = ["timestamp", "service", "project__name", "amount"]
    ordering = ["-timestamp", "id"]
    pagination_class = PageNumberPagination

    @extend_schema(
        summary="List billing ledger entries",
        parameters=[
            OpenApiParameter(name, str, required=False)
            for name in ("project", "experiment", "run", "service", "cause_kind", "cause_id")
        ]
        + [OpenApiParameter("usage", bool, required=False, description="Only charges")],
        responses={200: BillingTelemetrySerializer(many=True)},
    )
    def get(self, request, *args, **kwargs):
        return self.list(request, *args, **kwargs)

    def get_queryset(self):
        rows = BillingTelemetry.objects.filter(user=self.request.user)
        if isinstance(self.request.auth, APIToken) and not self.request.auth.is_account_scoped:
            # A project key reads its project's entries, not the whole account's.
            rows = rows.filter(project_id__in=self.request.auth.allowed_project_ids())
        query = self.request.query_params
        filters = {
            "project_id": query.get("project"),
            "experiment_id": query.get("experiment"),
            "run_id": query.get("run"),
            "service": query.get("service"),
            "cause_kind": query.get("cause_kind"),
            "cause_id": query.get("cause_id"),
        }
        try:
            rows = rows.filter(**{key: value for key, value in filters.items() if value})
        except DjangoValidationError:
            raise drf_serializers.ValidationError("A filter names no valid id.") from None
        if query.get("usage") in ("true", "1"):
            rows = rows.filter(amount__lt=0)
        return (
            rows.select_related("project", "actor")
            .annotate(
                service_name=Case(
                    *[
                        When(service=key, then=Value(label))
                        for key, label in BillingService.choices
                    ],
                    default=Concat(
                        Upper(Substr("service", 1, 1)),
                        Substr(Replace(F("service"), Value("-"), Value(" ")), 2),
                    ),
                )
            )
            .order_by("-timestamp")
        )


class BillingExperimentQuerySerializer(drf_serializers.Serializer):
    project = drf_serializers.UUIDField()


class BillingExperimentSerializer(drf_serializers.ModelSerializer):
    class Meta:
        model = Experiment
        fields = ["id", "name"]
        read_only_fields = fields


class BillingExperimentsView(generics.ListAPIView):
    permission_classes = [IsAuthenticated]
    serializer_class = BillingExperimentSerializer
    pagination_class = None

    @extend_schema(
        parameters=[BillingExperimentQuerySerializer],
        responses=BillingExperimentSerializer(many=True),
    )
    def get(self, request, *args, **kwargs):
        return self.list(request, *args, **kwargs)

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Experiment.objects.none()
        query = BillingExperimentQuerySerializer(data=self.request.query_params)
        query.is_valid(raise_exception=True)
        rows = BillingTelemetry.objects.filter(
            user=self.request.user, project=query.validated_data["project"]
        )
        if isinstance(self.request.auth, APIToken) and not self.request.auth.is_account_scoped:
            rows = rows.filter(project_id__in=self.request.auth.allowed_project_ids())
        return Experiment.objects.filter(
            project_id=query.validated_data["project"], pk__in=rows.values("experiment_id")
        ).order_by("name", "id")


class CreditTopUpView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(
        summary="Buy credits (one-time Stripe Checkout)",
        request=CreditTopUpRequestSerializer,
        responses={200: CheckoutSessionResponseSerializer},
    )
    def post(self, request):
        if not configure_stripe():
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        payload = CreditTopUpRequestSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        try:
            url = create_topup_session(request.user, payload.validated_data["amount_usd"])
        except PurchaseUnavailable:
            return Response(
                {"detail": "Credit purchases are not configured."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        except stripe.StripeError:
            logger.exception("Stripe top-up session create failed for user_id=%s", request.user.pk)
            return _stripe_failure()
        return Response(CheckoutSessionResponseSerializer({"checkout_url": url}).data)


class CreditTopUpConfirmView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(
        summary="Confirm a credit purchase after Stripe Checkout",
        request=CreditTopUpConfirmRequestSerializer,
        responses={200: CreditTopUpConfirmationSerializer},
    )
    def post(self, request):
        if not configure_stripe():
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        payload = CreditTopUpConfirmRequestSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        try:
            paid = confirm_session(request.user, payload.validated_data["session_id"])
        except SessionNotFound:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        except stripe.StripeError:
            logger.exception("Stripe session confirm failed for user_id=%s", request.user.pk)
            return _stripe_failure()
        data = {"paid": paid, "account": account_payload(request.user)}
        return Response(CreditTopUpConfirmationSerializer(data).data)


class StripeWebhookView(APIView):
    permission_classes = [AllowAny]
    authentication_classes: list = []

    @extend_schema(exclude=True)
    def post(self, request):
        if not configure_stripe():
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)

        webhook_secret = (getattr(settings, "STRIPE_WEBHOOK_SECRET", "") or "").strip()
        if not webhook_secret:
            logger.error("Stripe webhook received but STRIPE_WEBHOOK_SECRET is not configured.")
            return Response(
                {"detail": "Webhook secret not configured."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        sig_header = request.headers.get("Stripe-Signature", "")
        try:
            event = stripe.Webhook.construct_event(request.body, sig_header, webhook_secret)
        except ValueError:
            return Response({"detail": "Invalid payload."}, status=status.HTTP_400_BAD_REQUEST)
        except stripe.SignatureVerificationError:
            return Response({"detail": "Invalid signature."}, status=status.HTTP_401_UNAUTHORIZED)

        if event["type"] not in WEBHOOK_EVENTS:
            return Response(status=status.HTTP_204_NO_CONTENT)
        try:
            grant_from_session(event["data"]["object"])
        except Exception:
            logger.exception("%s handler failed", event["type"])
            return Response(
                {"detail": "Webhook handling error."},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )
        return Response(status=status.HTTP_204_NO_CONTENT)
