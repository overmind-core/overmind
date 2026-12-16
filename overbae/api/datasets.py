from __future__ import annotations

import json
import logging

from django.conf import settings
from django.db import connections, transaction
from django.db.models import Prefetch, prefetch_related_objects
from django.http import FileResponse, StreamingHttpResponse
from django.shortcuts import get_object_or_404
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_view
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response

from overbae.api.dataset_serializers import (
    ColumnStatSerializer,
    DatasetCreateSerializer,
    DatasetPairSerializer,
    DatasetPreparationSerializer,
    DatasetSerializer,
    DatasetSplitCreateSerializer,
    RowsPageSerializer,
    SourceSerializer,
)
from overbae.api.scoping import project_ids_for
from overbae.api.workbench import WorkbenchActions
from overbae.core.errors import DatasetError
from overbae.models import Capability, Cell, Dataset, DatasetTransfer, Project
from overbae.services.assistant import threads
from overbae.services.datasets import diff as diff_svc
from overbae.services.datasets import (
    dispatch,
    events,
    files,
    imports,
    lifecycle,
    paths,
    preparation,
    selection,
    store,
    workbench,
)
from overbae.services.datasets import export as export_svc
from overbae.services.datasets.versions import resolve_cell

logger = logging.getLogger(__name__)

_ROW_PAGE_MAX = 500


def _stamp(dataset_id):
    """When the dataset last changed, on a connection that does not stay open with the
    stream that asks."""
    try:
        return Dataset.objects.filter(pk=dataset_id).values_list("updated_at", flat=True).first()
    finally:
        connections.close_all()


class ServerSentEventRenderer(JSONRenderer):
    media_type = "text/event-stream"
    format = "sse"


def _error(exc: DatasetError, http_status: int = 409) -> Response:
    return Response({"detail": exc.detail, "code": exc.code}, status=http_status)


_CELL_PARAM = OpenApiParameter(
    "cell",
    OpenApiTypes.STR,
    OpenApiParameter.QUERY,
    description="a cell id or a version such as 1.2; default = active",
)


@extend_schema_view(
    list=extend_schema(
        summary="List datasets",
        parameters=[
            OpenApiParameter("project", OpenApiTypes.UUID, OpenApiParameter.QUERY),
            OpenApiParameter("capability", OpenApiTypes.UUID, OpenApiParameter.QUERY),
            OpenApiParameter("search", OpenApiTypes.STR, OpenApiParameter.QUERY),
        ],
    ),
    retrieve=extend_schema(summary="Get a dataset with its cells and source evidence"),
    partial_update=extend_schema(
        summary="Rename a dataset, set its capability (until a version is used), or its active cell"
    ),
    destroy=extend_schema(summary="Delete a dataset (refused while a version is used)"),
)
class DatasetViewSet(WorkbenchActions, viewsets.ModelViewSet):
    serializer_class = DatasetSerializer
    lookup_field = "id"
    lookup_value_regex = "[0-9a-f-]{36}"
    http_method_names = ["get", "post", "patch", "delete", "head", "options"]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Dataset.objects.none()
        qs = (
            Dataset.objects.filter(
                project_id__in=project_ids_for(self.request.user, self.request.auth)
            )
            .select_related("capability")
            .prefetch_related(Prefetch("cells", queryset=Cell.objects.order_by("position")))
        )
        if self.action != "list":
            return qs
        params = self.request.query_params
        if params.get("project"):
            qs = qs.filter(project_id=params["project"])
        if params.get("capability"):
            qs = qs.filter(capability_id=params["capability"])
        if params.get("search"):
            qs = qs.filter(name__icontains=params["search"])
        return qs.order_by("-updated_at")

    def get_serializer_context(self):
        return {**super().get_serializer_context(), "summary": self.action == "list"}

    @extend_schema(parameters=[_CELL_PARAM], responses={200: DatasetPreparationSerializer})
    @action(detail=True, methods=["get"], url_path="preparation")
    def preparation(self, request, id=None):
        dataset = self.get_object()
        try:
            cell = (
                resolve_cell(dataset, request.query_params["cell"])
                if request.query_params.get("cell")
                else dataset.active_cell
            )
            process = preparation.describe(dataset, cell=cell)
        except DatasetError as exc:
            return _error(exc)
        return Response(DatasetPreparationSerializer(process).data)

    @extend_schema(
        summary="Create a dataset from a file, pasted rows or traces",
        request=DatasetCreateSerializer,
        responses={201: DatasetSerializer},
    )
    def create(self, request, *args, **kwargs):
        body = DatasetCreateSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        data = body.validated_data
        project, capability, source = self._create_target(request, data)
        try:
            with transaction.atomic():
                dataset = dispatch.create_dataset(
                    project=project,
                    user=request.user if request.user.is_authenticated else None,
                    name=data["name"].strip(),
                    source=source,
                    brief=data["brief"],
                    capability=capability,
                    infer_capability="capability" not in data,
                )
                if data["prepare"] and source and request.user.is_authenticated:
                    threads.queue_first_pass(dataset, request.user)
                # Before commit the new dataset cannot yet have derived workspaces or consumers.
                prefetch_related_objects([dataset], "cells")
                context = {
                    "workspace_ids": {str(dataset.pk): dataset.pk},
                    "dataset_roles": {},
                }
                if not data["prepare"]:
                    context["current_work"] = {}
                created = DatasetSerializer(dataset, context=context).data
        except DatasetError as exc:
            raise ValidationError({"detail": exc.detail, "code": exc.code}) from exc
        return Response(created, status=status.HTTP_201_CREATED)

    @extend_schema(
        summary="Create a train dataset and an eval dataset from one source",
        request=DatasetSplitCreateSerializer,
        responses={201: DatasetPairSerializer},
    )
    @action(detail=False, methods=["post"], url_path="split")
    def split(self, request):
        body = DatasetSplitCreateSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        data = body.validated_data
        project, capability, source = self._create_target(request, data)
        try:
            with transaction.atomic():
                train, evaluation = dispatch.create_split(
                    project=project,
                    user=request.user if request.user.is_authenticated else None,
                    name=data["name"].strip(),
                    source=source,
                    brief=data["brief"],
                    eval_percent=data["eval_percent"],
                    position=data["position"],
                    group_by=data["group_by"],
                    stratify_by=data["stratify_by"],
                    deduplicate=data["deduplicate"],
                    capability=capability,
                    infer_capability="capability" not in data,
                )
                if data["prepare"] and request.user.is_authenticated:
                    threads.queue_first_pass(train, request.user, split=True)
        except DatasetError as exc:
            raise ValidationError({"detail": exc.detail, "code": exc.code}) from exc
        return Response(
            {"train": DatasetSerializer(train).data, "eval": DatasetSerializer(evaluation).data},
            status=status.HTTP_201_CREATED,
        )

    def _create_target(self, request, data: dict) -> tuple[Project, Capability | None, dict]:
        project = get_object_or_404(
            Project, pk=data["project"], id__in=project_ids_for(request.user, request.auth)
        )
        capability = (
            get_object_or_404(Capability, pk=data["capability"], project=project)
            if data.get("capability")
            else None
        )
        source = self._source_payload(data["source"], project) if data.get("source") else {}
        if capability is None and source.get("llm_calls"):
            capability = get_object_or_404(
                Capability, pk=source["llm_calls"]["capability_id"], project=project
            )
        if (
            capability is not None
            and source.get("llm_calls")
            and str(capability.id) != source["llm_calls"]["capability_id"]
        ):
            raise ValidationError(
                {"capability": "The capability does not match the LLM call selection."}
            )
        return project, capability, source

    @extend_schema(request=SourceSerializer, responses={202: DatasetSerializer})
    @action(detail=True, methods=["post"], url_path="source")
    def source(self, request, id=None):
        dataset = self.get_object()
        body = SourceSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        source = self._source_payload(body.validated_data, dataset.project)
        try:
            dispatch.attach_source(dataset, request.user, source)
        except DatasetError as exc:
            return _error(exc)
        return Response(DatasetSerializer(dataset).data, status=202)

    @extend_schema(request=None, responses={202: DatasetSerializer})
    @action(detail=True, methods=["post"], url_path="resume-import")
    def resume_import(self, request, id=None):
        dataset = self.get_object()
        try:
            imports.resume_dataset(dataset)
        except DatasetError as exc:
            return _error(exc)
        return Response(DatasetSerializer(dataset).data, status=202)

    @extend_schema(responses={(200, "application/octet-stream"): OpenApiTypes.BINARY})
    @action(detail=True, methods=["get"], url_path=r"sources/(?P<artifact_id>[0-9a-f]{64})")
    def source_file(self, request, id=None, artifact_id=None):
        dataset = self.get_object()
        artifact = next(
            (item for item in dataset.source_spec.get("sources", []) if item["id"] == artifact_id),
            None,
        )
        if artifact is None:
            raise NotFound("No such source file.")
        path = paths.source_path(dataset.id, artifact_id)
        if not path.is_file():
            raise NotFound("The source file is unavailable.")
        return FileResponse(path.open("rb"), as_attachment=True, filename=artifact["filename"])

    @staticmethod
    def _source_payload(source: dict, project: Project) -> dict:
        staged = source.get("uploads") or ([source["upload_id"]] if source.get("upload_id") else [])
        if staged and (
            any(files.managed_upload(value) for value in staged)
            or DatasetTransfer.objects.filter(upload_id__in=staged).exists()
        ):
            raise ValidationError(
                {"source": "Publish this file through its dataset transfer receipt."}
            )
        payload = {k: v for k, v in source.items() if v not in (None, "", [])}
        if payload.get("llm_calls") is not None:
            from overbae.services.datasets.llm_calls import Selection, SelectionError

            try:
                picked = Selection.parse(payload["llm_calls"])
                matched = picked.count(project.id)
            except SelectionError as exc:
                raise ValidationError({"source": str(exc)}) from exc
            if matched == 0:
                raise ValidationError({"source": "No LLM calls match the selection."})
            payload["llm_calls"] = picked.spec()
        if payload.get("traces") is not None:
            try:
                traces = selection.TraceSource.parse(payload["traces"])
                matched = traces.count(project.id)
            except selection.TraceSourceError as exc:
                raise ValidationError({"source": str(exc)}) from exc
            if matched == 0:
                raise ValidationError({"source": "No traces match the selection."})
            payload["traces"] = traces.spec()
        if payload.get("text"):
            try:
                payload["rows"] = files.parse_text(
                    payload.pop("text"), filename=payload.get("filename") or ""
                )
            except files.FileError as exc:
                raise ValidationError({"source": str(exc)}) from exc
            if not payload["rows"]:
                raise ValidationError({"source": "Nothing to read."})
        if payload.get("upload_id") and files.upload_received(payload["upload_id"]) == 0:
            raise ValidationError({"source": "The upload is empty or has expired."})
        for upload_id in payload.get("uploads", []):
            if not files.upload_filename(upload_id) or files.upload_received(upload_id) == 0:
                raise ValidationError({"source": "An upload is empty or has expired."})
        return payload

    def perform_update(self, serializer):
        dataset = serializer.instance
        data = serializer.validated_data
        try:
            serializer.instance = workbench.update_dataset(dataset, **data)
        except DatasetError as exc:
            raise ValidationError({"detail": exc.detail, "code": exc.code}) from exc

    def destroy(self, request, *args, **kwargs):
        dataset = self.get_object()
        try:
            lifecycle.delete_dataset(dataset)
        except DatasetError as exc:
            return _error(exc)
        return Response(status=status.HTTP_204_NO_CONTENT)

    def _frame(self, dataset: Dataset, cell: Cell):
        path = paths.cell_path(dataset.id, cell.id)
        if not cell.fingerprint or not path.exists():
            raise NotFound("That cell has no frame. Run the chain.")
        return path

    def _table(self, dataset: Dataset, request) -> tuple:
        """``?cell=`` picks a frame by id or version; default = the active cell."""
        try:
            cell = resolve_cell(dataset, request.query_params.get("cell"))
        except DatasetError as exc:
            raise NotFound(exc.detail) from exc
        return self._frame(dataset, cell), cell

    @extend_schema(
        summary="A page of rows from a cell's frame, with diff marks against its recorded single input",
        parameters=[
            _CELL_PARAM,
            OpenApiParameter("offset", OpenApiTypes.INT, OpenApiParameter.QUERY),
            OpenApiParameter("limit", OpenApiTypes.INT, OpenApiParameter.QUERY),
            OpenApiParameter("sort", OpenApiTypes.STR, OpenApiParameter.QUERY),
            OpenApiParameter("dir", OpenApiTypes.STR, OpenApiParameter.QUERY),
            OpenApiParameter(
                "filters",
                OpenApiTypes.STR,
                OpenApiParameter.QUERY,
                description="JSON list of {field, op, value}",
            ),
            OpenApiParameter("search", OpenApiTypes.STR, OpenApiParameter.QUERY),
            OpenApiParameter("diff", OpenApiTypes.BOOL, OpenApiParameter.QUERY),
        ],
        responses={200: RowsPageSerializer},
    )
    @action(detail=True, methods=["get"], url_path="rows")
    def rows(self, request, id=None):
        dataset = self.get_object()
        path, cell = self._table(dataset, request)
        params = request.query_params
        try:
            offset = max(0, int(params.get("offset", 0)))
            limit = min(_ROW_PAGE_MAX, max(1, int(params.get("limit", 50))))
        except ValueError:
            raise ValidationError({"detail": "offset and limit must be integers."}) from None
        filters = []
        if params.get("filters"):
            try:
                filters = json.loads(params["filters"])
            except ValueError:
                raise ValidationError({"filters": "must be a JSON list."}) from None
            if not isinstance(filters, list):
                raise ValidationError({"filters": "must be a JSON list."})
        try:
            page = store.page(
                path,
                offset=offset,
                limit=limit,
                sort=params.get("sort") or None,
                direction="desc" if params.get("dir") == "desc" else "asc",
                filters=filters,
                search=params.get("search") or "",
            )
        except store.StoreError as exc:
            raise ValidationError({"detail": str(exc)}) from exc
        marks: dict = {}
        if params.get("diff") not in (None, "", "0", "false") and cell.position > 0:
            parents = preparation.input_cells(cell)
            before = parents[0] if len(parents) == 1 else None
            if before is not None:
                source_rows = [
                    int(r["source_row"]) for r in page["rows"] if r.get("source_row") is not None
                ]
                marks = diff_svc.marks(self._frame(before.dataset, before), path, source_rows)
        return Response(
            RowsPageSerializer({**page, "offset": offset, "limit": limit, "marks": marks}).data
        )

    @extend_schema(summary="One row by index", parameters=[_CELL_PARAM])
    @action(detail=True, methods=["get"], url_path=r"rows/(?P<index>\d+)")
    def row(self, request, id=None, index=None):
        dataset = self.get_object()
        path, _cell = self._table(dataset, request)
        row = store.read_row(path, int(index))
        if row is None:
            raise NotFound("No row at that index.")
        return Response({"index": int(index), "row": row})

    @extend_schema(
        summary="Per-column stats of a cell's frame",
        parameters=[_CELL_PARAM],
        responses={200: ColumnStatSerializer(many=True)},
    )
    @action(detail=True, methods=["get"], url_path="columns", pagination_class=None)
    def columns(self, request, id=None):
        dataset = self.get_object()
        path, _cell = self._table(dataset, request)
        try:
            values = store.column_stats(path, fingerprint=_cell.fingerprint)
        except store.StoreError as exc:
            raise ValidationError(
                {"detail": "Dataset statistics are unavailable. Retry shortly."}
            ) from exc
        return Response(ColumnStatSerializer(values, many=True).data)

    @extend_schema(
        summary="Download a cell's frame as JSONL or CSV; a raw stream, never a use",
        parameters=[
            _CELL_PARAM,
            OpenApiParameter(
                "fmt",
                OpenApiTypes.STR,
                OpenApiParameter.QUERY,
                description="jsonl (default) | csv",
            ),
        ],
        responses={
            (200, "application/x-ndjson"): OpenApiTypes.BINARY,
            (200, "text/csv"): OpenApiTypes.BINARY,
        },
    )
    @action(detail=True, methods=["get"], url_path="export")
    def export(self, request, id=None):
        dataset = self.get_object()
        path, cell = self._table(dataset, request)
        fmt = "csv" if request.query_params.get("fmt") == "csv" else "jsonl"
        version = dataset.versions().get(cell.id, "")
        label = f"{dataset.name or 'dataset'}-{version or 'source'}"
        chunks, content_type, ext = export_svc.stream(path, fmt)
        response = StreamingHttpResponse(chunks, content_type=content_type)
        safe = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in label)
        response["Content-Disposition"] = f'attachment; filename="{safe}.{ext}"'
        response["X-Overmind-Cell"] = str(cell.id)
        response["X-Overmind-Version"] = version
        response["X-Overmind-Fingerprint"] = cell.fingerprint
        return response

    def get_renderers(self):
        if getattr(self, "action", None) == "events":
            return [JSONRenderer(), ServerSentEventRenderer()]
        return super().get_renderers()

    @extend_schema(
        summary="Dataset event stream (SSE): what changed in the dataset and its conversation"
    )
    @action(detail=True, methods=["get"], url_path="events")
    def events(self, request, id=None):
        from asgiref.sync import sync_to_async

        dataset = self.get_object()
        ch = events.channel(dataset.id)

        # Must stay a native async generator: under ASGI a sync generator sends an empty body.
        async def event_stream():
            import redis.asyncio as aredis

            # Django closes a request's connection only once the response ends, which for
            # a stream is minutes away: one held connection per open stream.
            await sync_to_async(connections.close_all)()
            r = aredis.from_url(settings.CELERY_BROKER_URL, decode_responses=True)
            pubsub = r.pubsub()
            try:
                # Subscribed first: a change after the page's reads reaches it. Redis
                # confirms with the first message; only from then is no change missed.
                await pubsub.subscribe(ch)
                await pubsub.get_message(timeout=5.0)
                # A page whose dataset changed before this point reads it again.
                stamp = await sync_to_async(_stamp)(dataset.pk)
                connected = {"type": "connected", "updated_at": stamp and stamp.isoformat()}
                yield f"data: {json.dumps(connected, default=str)}\n\n"
                idle = 0.0
                while True:
                    message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=5.0)
                    if message is None:
                        idle += 5.0
                        if idle >= 15.0:
                            idle = 0.0
                            yield ": ping\n\n"
                        continue
                    idle = 0.0
                    yield f"data: {message['data']}\n\n"
            finally:
                try:
                    await pubsub.unsubscribe(ch)
                    await pubsub.aclose()
                    await r.aclose()
                except Exception:  # noqa: BLE001
                    logger.debug("events stream teardown failed", exc_info=True)

        response = StreamingHttpResponse(event_stream(), content_type="text/event-stream")
        response["Cache-Control"] = "no-cache"
        response["X-Accel-Buffering"] = "no"
        return response
