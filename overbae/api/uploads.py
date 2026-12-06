"""Chunked file staging and row counts before dataset creation."""

from __future__ import annotations

from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.parsers import BaseParser, JSONParser
from rest_framework.response import Response

from overbae.models import DatasetTransfer
from overbae.services.datasets import files


class BeginUploadSerializer(serializers.Serializer):
    filename = serializers.CharField(max_length=255)


class UploadStateSerializer(serializers.Serializer):
    upload_id = serializers.CharField()
    received = serializers.IntegerField()


class UploadReservedSerializer(serializers.Serializer):
    upload_id = serializers.CharField()
    filename = serializers.CharField()
    chunk_bytes = serializers.IntegerField()
    max_bytes = serializers.IntegerField()


class UploadReadOptionsSerializer(serializers.Serializer):
    delimiter = serializers.ChoiceField(choices=list(files.DELIMITERS), required=False)
    encoding = serializers.ChoiceField(choices=files.ENCODINGS, required=False)
    header = serializers.BooleanField(
        required=False, help_text="Whether the first row holds the column names."
    )
    sheet = serializers.CharField(
        max_length=255, required=False, help_text="One workbook sheet; absent reads every sheet."
    )


class InspectUploadSerializer(serializers.Serializer):
    size = serializers.IntegerField(min_value=0, max_value=files.MAX_UPLOAD_BYTES)
    preview = serializers.BooleanField(
        default=False, help_text="Also return the first rows, their columns and the sheets."
    )
    options = UploadReadOptionsSerializer(required=False)


class UploadInspectionSerializer(serializers.Serializer):
    filename = serializers.CharField()
    bytes = serializers.IntegerField()
    rows = serializers.IntegerField(allow_null=True)
    options = UploadReadOptionsSerializer(required=False)
    sheets = serializers.ListField(child=serializers.CharField(), required=False)
    columns = serializers.ListField(child=serializers.CharField(), required=False)
    preview = serializers.ListField(
        child=serializers.DictField(child=serializers.CharField(allow_blank=True)),
        required=False,
    )


class OctetStreamParser(BaseParser):
    """Hands the view the raw body. Without it DRF's FileUploadParser matches
    ``*/*`` and 400s every chunk for having no Content-Disposition filename."""

    media_type = "*/*"

    def parse(self, stream, media_type=None, parser_context=None):
        return stream.read()


class UploadViewSet(viewsets.ViewSet):
    """Parsers must stay declared on the class: ``@action`` initkwargs only apply
    through the router, so an action-level parser silently reverts elsewhere."""

    parser_classes = [JSONParser, OctetStreamParser]
    lookup_value_regex = "[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if kwargs.get("pk") and (
            files.managed_upload(kwargs["pk"])
            or DatasetTransfer.objects.filter(upload_id=kwargs["pk"]).exists()
        ):
            raise PermissionDenied("Use the project-scoped dataset transfer receipt.")

    @extend_schema(
        summary="Validate an uploaded file, count its rows and preview them",
        request=InspectUploadSerializer,
        responses={200: UploadInspectionSerializer},
    )
    @action(detail=True, methods=["post"], url_path="inspect")
    def inspect(self, request, pk=None):
        upload_id = str(serializers.UUIDField().run_validation(pk))
        payload = InspectUploadSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        try:
            result = files.inspect_upload(upload_id, **payload.validated_data)
        except files.FileError as exc:
            raise ValidationError({"detail": exc.detail}) from exc
        return Response(UploadInspectionSerializer(result).data)

    @extend_schema(
        summary="Reserve a chunked upload",
        request=BeginUploadSerializer,
        responses={201: UploadReservedSerializer},
    )
    def create(self, request):
        payload = BeginUploadSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        try:
            upload_id, name = files.begin_upload(payload.validated_data["filename"])
        except files.FileError as exc:
            raise ValidationError({"detail": exc.detail}) from exc
        return Response(
            UploadReservedSerializer(
                {
                    "upload_id": upload_id,
                    "filename": name,
                    "chunk_bytes": files.CHUNK_BYTES,
                    "max_bytes": files.upload_byte_limit(name),
                }
            ).data,
            status=status.HTTP_201_CREATED,
        )

    @extend_schema(
        summary="Bytes stored so far — where a resuming client continues",
        responses={200: UploadStateSerializer},
    )
    def retrieve(self, request, pk=None):
        return Response({"upload_id": pk, "received": files.upload_received(pk)})

    @extend_schema(
        summary="Append one chunk at a byte offset",
        parameters=[OpenApiParameter("offset", OpenApiTypes.INT, OpenApiParameter.QUERY)],
        request={"application/octet-stream": OpenApiTypes.BINARY},
        responses={200: UploadStateSerializer},
    )
    @action(detail=True, methods=["put"], url_path="chunk")
    def chunk(self, request, pk=None):
        try:
            offset = int(request.query_params.get("offset", "0"))
        except (TypeError, ValueError):
            return Response({"detail": "offset must be an integer."}, status=400)
        body = request.data if isinstance(request.data, bytes) else b""
        try:
            size = files.append_chunk(pk, offset, body)
        except files.FileError as exc:
            return Response({"detail": exc.detail}, status=status.HTTP_409_CONFLICT)
        return Response({"upload_id": pk, "received": size})
