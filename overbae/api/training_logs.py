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

from overbae.services import training_live_progress, training_logs


class TrainingExecutionLogSerializer(serializers.Serializer):
    output = serializers.CharField(allow_blank=True)
    truncated = serializers.BooleanField()
    status = serializers.CharField()
    unavailable = serializers.BooleanField()


class TrainingLogQuerySerializer(serializers.Serializer):
    stream = serializers.BooleanField(default=False)


class TrainingStepSerializer(serializers.Serializer):
    step = serializers.IntegerField(min_value=0)
    total_steps = serializers.IntegerField(min_value=1)


class TrainingLogsMixin:
    @extend_schema(
        summary="Stream completed training steps",
        responses={(200, "text/event-stream"): OpenApiTypes.BINARY},
    )
    @action(detail=True, methods=["get"], url_path="live-progress")
    def live_progress(self, request, id=None):
        job = self.get_object()
        call_id = job.remote_job_id.rsplit(":", 1)[-1] if job.remote_job_id else ""

        def authorized():
            try:
                current = self.get_object()
                return current.remote_job_id == job.remote_job_id and current.status == "running"
            finally:
                connections.close_all()

        async def events():
            yield 'data: {"type":"connected"}\n\n'
            if job.status != "running" or not call_id.startswith("fc-"):
                return
            last_step = (job.progress or {}).get("trained_steps")
            last_step = last_step if type(last_step) is int else -1
            try:
                async with asyncio.timeout(25):
                    async for progress in training_live_progress.stream(call_id):
                        if progress["step"] <= last_step:
                            continue
                        last_step = progress["step"]
                        if not await sync_to_async(authorized)():
                            return
                        payload = TrainingStepSerializer(progress).data
                        yield f"data: {json.dumps({'type': 'step', 'attempt': call_id, **payload})}\n\n"
            except TimeoutError:
                return

        response = StreamingHttpResponse(events(), content_type="text/event-stream")
        response["Cache-Control"] = "no-cache"
        response["X-Accel-Buffering"] = "no"
        return response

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
