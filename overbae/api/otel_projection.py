"""Collector projection into the product ``Span`` table.

The collector already authorized the project. This route does not parse OTLP
and does not resolve a project from the payload. MCP observability keeps
reading the rows this write produces; it does not call this endpoint.
"""

from __future__ import annotations

import hmac

from django.conf import settings
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.permissions import BasePermission
from rest_framework.response import Response
from rest_framework.views import APIView

from overbae.api.otlp import project_span_records
from overbae.models import Project


class HasOtelProjectionToken(BasePermission):
    def has_permission(self, request, view):
        expected = settings.OTEL_PROJECTION_TOKEN
        scheme, _, value = request.headers.get("Authorization", "").partition(" ")
        return (
            bool(expected)
            and scheme == "Bearer"
            and len(value) == len(expected)
            and hmac.compare_digest(value, expected)
        )


class SpanRecordSerializer(serializers.Serializer):
    span_id = serializers.CharField()
    trace_id = serializers.CharField()
    parent_span_id = serializers.CharField(allow_null=True, required=False, allow_blank=True)
    name = serializers.CharField(allow_blank=True, required=False, max_length=255)
    kind = serializers.IntegerField(min_value=0, max_value=5, required=False)
    start_time_ns = serializers.IntegerField(min_value=0)
    end_time_ns = serializers.IntegerField(min_value=0)
    duration_ns = serializers.IntegerField(min_value=0, required=False)
    status_code = serializers.IntegerField(min_value=0, max_value=2, required=False)
    status_message = serializers.CharField(allow_blank=True, required=False)
    service_name = serializers.CharField(allow_blank=True, required=False, max_length=255)
    resource_attrs = serializers.JSONField(required=False)
    scope_name = serializers.CharField(allow_blank=True, required=False)
    scope_version = serializers.CharField(allow_blank=True, required=False, max_length=64)
    attributes = serializers.JSONField(required=False)
    events = serializers.JSONField(required=False)
    links = serializers.JSONField(required=False)

    def validate_span_id(self, value):
        return _hex(value, 16, "span_id")

    def validate_trace_id(self, value):
        return _hex(value, 32, "trace_id")

    def validate_parent_span_id(self, value):
        if not value:
            return None
        return _hex(value, 16, "parent_span_id")

    def validate_attributes(self, value):
        return _object(value, "attributes")

    def validate_resource_attrs(self, value):
        return _object(value, "resource_attrs")

    def validate_events(self, value):
        return _array(value, "events")

    def validate_links(self, value):
        return _array(value, "links")


class ProjectSpansSerializer(serializers.Serializer):
    project_id = serializers.UUIDField()
    spans = SpanRecordSerializer(many=True)


class ProjectSpansResponseSerializer(serializers.Serializer):
    spans_ingested = serializers.IntegerField()
    spans_post_processed = serializers.IntegerField()
    spans_rejected = serializers.IntegerField()


class DetailSerializer(serializers.Serializer):
    detail = serializers.CharField()


def _object(value, field: str) -> dict:
    if not isinstance(value, dict):
        raise serializers.ValidationError(f"{field} must be an object.")
    return value


def _array(value, field: str) -> list:
    if not isinstance(value, list):
        raise serializers.ValidationError(f"{field} must be an array.")
    return value


def _hex(value: str, length: int, field: str) -> str:
    if len(value) != length or any(char not in "0123456789abcdefABCDEF" for char in value):
        raise serializers.ValidationError(f"{field} must be {length} hex characters.")
    return value.lower()


@extend_schema(exclude=True)
class ProjectSpansView(APIView):
    authentication_classes = []
    permission_classes = [HasOtelProjectionToken]

    def post(self, request):
        body = ProjectSpansSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        project = Project.objects.filter(
            id=body.validated_data["project_id"], is_active=True
        ).first()
        if project is None:
            return Response(DetailSerializer({"detail": "Project not found."}).data, status=404)
        result = project_span_records(project, body.validated_data["spans"])
        return Response(ProjectSpansResponseSerializer(result).data)
