import asyncio
import logging
from contextlib import AsyncExitStack

import redis.asyncio as redis
from asgiref.sync import sync_to_async
from django.conf import settings
from django.db import connections
from django.http import Http404, StreamingHttpResponse
from drf_spectacular.utils import OpenApiTypes, extend_schema
from redis.exceptions import RedisError
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.renderers import JSONRenderer

logger = logging.getLogger(__name__)


class LiveDetailMixin:
    lookup_field = "pk"

    def live_channel(self):
        return None

    @extend_schema(
        summary="Stream changes to the authorized detail record",
        responses={(200, "text/event-stream"): OpenApiTypes.BINARY},
    )
    @action(detail=True, methods=["get"])
    def live(self, request, **kwargs):
        def read():
            detail = self.retrieve(request, **{self.lookup_field: kwargs[self.lookup_field]})
            return JSONRenderer().render({"type": "detail", "record": detail.data})

        def refresh():
            try:
                return read()
            except (Http404, PermissionDenied):
                return None
            finally:
                connections.close_all()

        initial = read()
        channel = self.live_channel()

        async def stream():
            await sync_to_async(connections.close_all)()
            yield b"data: " + initial + b"\n\n"
            previous = initial
            deadline = asyncio.get_running_loop().time() + 55
            async with AsyncExitStack() as stack:
                subscriber = None
                if channel and settings.CELERY_BROKER_URL.startswith(("redis://", "rediss://")):
                    try:
                        client = await stack.enter_async_context(
                            redis.from_url(settings.CELERY_BROKER_URL, socket_connect_timeout=1)
                        )
                        subscription = await stack.enter_async_context(client.pubsub())
                        await subscription.subscribe(channel)
                        subscriber = subscription
                    except RedisError:
                        logger.warning("Unable to subscribe to live activity", exc_info=True)
                while asyncio.get_running_loop().time() < deadline:
                    if subscriber:
                        # The subscribe acknowledgement closes the race with the first read.
                        try:
                            await subscriber.get_message(timeout=8)
                            await asyncio.sleep(0.12)
                            while await subscriber.get_message(timeout=0):
                                pass
                        except RedisError:
                            subscriber = None
                    else:
                        await asyncio.sleep(2)
                    current = await sync_to_async(refresh)()
                    if current is None:
                        yield b'data: {"type":"unavailable"}\n\n'
                        return
                    if current != previous:
                        yield b"data: " + current + b"\n\n"
                        previous = current
                    else:
                        yield b": keepalive\n\n"

        response = StreamingHttpResponse(stream(), content_type="text/event-stream")
        response["Cache-Control"] = "no-store"
        response["X-Accel-Buffering"] = "no"
        return response
