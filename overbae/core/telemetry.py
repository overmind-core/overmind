"""The platform's own telemetry: New Relic attributes, caught failures and log correlation.

Every request and task carries the IDs it acts on, failures the platform catches reach
New Relic as errors, and each log line names the same IDs and New Relic trace.
"""

from __future__ import annotations

import contextvars
import logging
import os
import re
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from uuid import UUID

import newrelic.agent
from django.apps import apps
from django.db import connection, transaction

RELEASE = os.environ.get("OVERMIND_RELEASE", "")

# New Relic keeps 255 bytes of an attribute, and ``affected`` holds two names and two IDs.
NAME_BYTES = 60

logger = logging.getLogger(__name__)

_attributes: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "telemetry_attributes", default=None
)
_subject: contextvars.ContextVar[tuple[str, Any] | None] = contextvars.ContextVar(
    "telemetry_subject", default=None
)
_request: contextvars.ContextVar[Any] = contextvars.ContextVar("telemetry_request", default=None)


class PlatformError(Exception):
    """A failure the platform caught and handled. New Relic groups these by message."""


def _clean(attributes: dict[str, Any]) -> dict[str, Any]:
    return {
        name: str(value) if isinstance(value, UUID) else value
        for name, value in attributes.items()
        if value is not None and value != ""
    }


@contextmanager
def scope() -> Iterator[None]:
    """Start a fresh attribute set for one request or task; worker threads are reused."""
    token = _attributes.set({"release": RELEASE} if RELEASE else {})
    try:
        yield
    finally:
        _attributes.reset(token)


def annotate(**attributes: Any) -> None:
    """Attach IDs to the current New Relic transaction and to later log lines."""
    values = _clean(attributes)
    if not values:
        return
    _attributes.set({**(_attributes.get() or {}), **values})
    newrelic.agent.add_custom_attributes(values.items())


@contextmanager
def job(
    name: str, *, queue: str, arguments: dict[str, Any], subject: tuple[str, Any] | None = None
) -> Iterator[None]:
    """One background job: its own New Relic transaction, carrying the IDs it was given.
    ``subject`` leads to the project it works for (``project_of``)."""
    ids = {
        key: value
        for key, value in arguments.items()
        if (key.endswith("_id") or key == "identifier") and isinstance(value, str | int)
    }
    application = newrelic.agent.application()
    with scope(), newrelic.agent.BackgroundTask(application, name=name, group="Job"):
        annotate(release=RELEASE, task=name, queue=queue, **ids)
        with working_for(subject):
            yield


@contextmanager
def working_for(subject: tuple[str, Any] | None) -> Iterator[None]:
    """Errors logged inside name the project that ``subject`` leads to."""
    token = _subject.set(subject)
    try:
        yield
    finally:
        _subject.reset(token)


def current() -> dict[str, Any]:
    return dict(_attributes.get() or {})


def ignore_transaction() -> None:
    newrelic.agent.ignore_transaction()


def project_of(subject: tuple[str, Any]) -> Any:
    """The project of a record, named as ``("Model.path__to__project", primary key)``."""
    where, pk = subject
    model, path = where.split(".")
    records = apps.get_model("overbae", model)._base_manager.filter(pk=pk)
    return records.values_list(path, flat=True).first()


def _short(name: str) -> str:
    return name.encode()[:NAME_BYTES].decode(errors="ignore") or "unnamed"


def affected(
    project_id: Any = None, user_id: Any = None, *, project_name: str = "", user_name: str = ""
) -> str:
    """Whom a failure hits, for the alert: the project, and the user or else its owner.

    The database may be what failed, and an event loop may not query it: then the IDs
    stand alone.
    """
    try:
        # Only a request or a job closes the connection of its thread afterwards.
        opened = connection.connection is None
        try:
            # A savepoint: a query that fails must not abort the caller's transaction.
            with transaction.atomic():
                if project_id is None and (subject := _subject.get()):
                    project_id = project_of(subject)
                if project_id and not (project_name and user_id):
                    projects = apps.get_model("overbae", "Project")._base_manager
                    found = projects.filter(pk=project_id).values("name", "owner_id").first() or {}
                    project_name = project_name or found.get("name", "")
                    user_id = user_id or found.get("owner_id")
                if user_id and not user_name:
                    users = apps.get_model("overbae", "User")._base_manager
                    user = users.filter(pk=user_id).first()
                    user_name = user.get_full_name() if user else ""
        finally:
            if opened:
                connection.close()
    except Exception:  # noqa: BLE001 - the alert goes out without the names
        logger.warning("Could not name the project and user of a failure", exc_info=True)
    if not project_id and not user_id:
        return "no project or user"
    project = f"project {_short(project_name)} ({project_id})"
    user = f"user {_short(user_name)} ({user_id})"
    return ", ".join([project] * bool(project_id) + [user] * bool(user_id))


def notice(exc_info, attributes: dict[str, Any]) -> None:
    values = {**current(), **_clean(attributes)}
    application = None if newrelic.agent.current_transaction() else newrelic.agent.application()
    newrelic.agent.notice_error(exc_info, attributes=values, application=application)


class NewRelicErrors(logging.Handler):
    """Error log records become New Relic errors, grouped by the unformatted message.

    Records with an exception keep its class; the rest become a PlatformError. Each one is
    a card in Slack, which shows ``log_message`` (the message with its values filled in and
    the exception's own text) and ``affected``.
    """

    def emit(self, record: logging.LogRecord) -> None:
        try:
            text = record.getMessage()
            failed = record.exc_info and record.exc_info[0] is not None
            if failed:
                text = f"{text}: {record.exc_info[1]}"
            known = {**current(), **_requester(), **vars(record)}
            who = {
                name: known[name]
                for name in ("project_id", "user_id", "project_name", "user_name")
                if known.get(name)
            }
            attributes = {
                "logger": record.name,
                "log_message": text,
                "affected": affected(**who),
            }
            if failed:
                notice(record.exc_info, attributes)
                return
            try:
                raise PlatformError(str(record.msg))
            except PlatformError:
                notice(sys.exc_info(), attributes)
        except Exception:
            self.handleError(record)


class LogContext(logging.Filter):
    """Adds the request or task IDs and the New Relic trace to each JSON log line."""

    def filter(self, record: logging.LogRecord) -> bool:
        for name, value in current().items():
            # What the log call names itself is more exact than what its request or job names.
            if not hasattr(record, name):
                setattr(record, name, value)
        linking = newrelic.agent.get_linking_metadata()
        for key in ("trace.id", "span.id"):
            if linking.get(key):
                setattr(record, key.replace(".", "_"), linking[key])
        return True


def _auth_kind(request) -> str:
    auth = getattr(request, "auth", None)
    if auth is not None:
        return type(auth).__name__
    user = getattr(request, "user", None)
    return "session" if user is not None and user.is_authenticated else "anonymous"


def _project_id(request) -> Any:
    # Only DRF views set request.auth; plain Django routes carry the project in the URL or query.
    project_id = getattr(getattr(request, "auth", None), "project_id", None)
    if project_id is None and request.resolver_match is not None:
        project_id = request.resolver_match.kwargs.get("project_id")
    return project_id or request.GET.get("project_id") or request.GET.get("project")


def _route(request) -> str | None:
    match = request.resolver_match
    if match is None:
        return None
    # DRF router routes anchor each part ("api/^projects/(?P<id>[^/.]+)/$"); keep inner carets.
    return "/" + re.sub(r"(^|/)\^", r"\1", match.route).removesuffix("$")


def request_attributes(request) -> dict[str, Any]:
    """Route, user, project and auth kind, once DRF has authenticated the request."""
    user = getattr(request, "user", None)
    return {
        "route": _route(request),
        "user_id": user.pk if user is not None and user.is_authenticated else None,
        "project_id": _project_id(request),
        "auth_kind": _auth_kind(request),
    }


def _requester() -> dict[str, Any]:
    """Who made the request that is being served. The view authenticates it, so its
    attributes name the user only once the view has returned; an error may come before."""
    if (request := _request.get()) is None:
        return {}
    try:
        return _clean(request_attributes(request))
    except Exception:  # noqa: BLE001 - reading the user may query the database that failed
        return {}


class RequestTelemetry:
    """Names the route, user and project on each Django request's New Relic transaction."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        with scope():
            token = _request.set(request)
            try:
                response = self.get_response(request)
            finally:
                _request.reset(token)
            # DRF authenticates inside the view and mirrors user and auth onto this request.
            attributes = request_attributes(request)
            annotate(**attributes)
            if response.status_code >= 500:
                # A crash outside DRF has no error log; the agent reports it by itself.
                annotate(affected=affected(attributes["project_id"], attributes["user_id"]))
            return response

    def process_view(self, request, view_func, view_args, view_kwargs):
        # Errors logged while the view runs carry the route and URL project. The user waits:
        # reading request.user here would load the session for every token-authenticated call.
        annotate(release=RELEASE, route=_route(request), project_id=_project_id(request))
