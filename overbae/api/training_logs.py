import asyncio
import json
import time

from asgiref.sync import async_to_sync, sync_to_async
from django.db import connections
from django.http import StreamingHttpResponse
from drf_spectacular.utils import OpenApiParameter, OpenApiTypes, extend_schema
from rest_framework import serializers
from rest_framework.decorators import action
from rest_framework.response import Response

from overbae.services import training_logs


class TrainingExecutionLogSerializer(serializers.Serializer):
    output = serializers.CharField(allow_blank=True)
    truncated = serializers.BooleanField()
    status = serializers.CharField()
    unavailable = serializers.BooleanField()


class TrainingLogQuerySerializer(serializers.Serializer):
    stream = serializers.BooleanField(default=False)


class TrainingLogsMixin:
    @extend_schema(
        summary="Read or stream the training execution log",
        parameters=[OpenApiParameter("stream", bool)],
        responses={
            (200, "application/json"): TrainingExecutionLogSerializer,
            (200, "text/event-stream"): OpenApiTypes.BINARY,
        },
    )
    @action(detail=True, methods=["get"], url_path="execution-log")
    def execution_log(self, request, id=None):
        query = TrainingLogQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        initial = training_logs.context(self.get_object())
        if not query.validated_data["stream"]:
            return Response(
                TrainingExecutionLogSerializer(async_to_sync(training_logs.snapshot)(initial)).data
            )

        def reload():
            try:
                return training_logs.context(self.get_object())
            finally:
                connections.close_all()

        async def events():
            yield 'data: {"type":"connected"}\n\n'
            deadline = time.monotonic() + 25
            while time.monotonic() < deadline:
                # Recheck project access on every observation, including reconnects.
                value = await sync_to_async(reload)()
                result = await training_logs.snapshot(value)
                payload = TrainingExecutionLogSerializer(result).data
                yield f"data: {json.dumps({'type': 'log', **payload})}\n\n"
                if result["status"] in {"succeeded", "failed", "cancelled"}:
                    return
                await asyncio.sleep(2)

        response = StreamingHttpResponse(events(), content_type="text/event-stream")
        response["Cache-Control"] = "no-cache"
        response["X-Accel-Buffering"] = "no"
        return response
