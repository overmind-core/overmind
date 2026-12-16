"""Project MCP connections as tools on the Overmind agent.

A connection is a named preset. Saving it lists the remote tools and stores that
manifest. The agent calls a stored tool by its prefixed name; the credential stays
on the connection.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
import secrets
from datetime import timedelta
from typing import Any
from urllib.parse import urlencode, urlsplit

import httpx
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from overbae.core.errors import InputValidationError
from overbae.models import ProjectMembership
from overbae.models.mcp_connection import McpAuthorization, McpConnection

logger = logging.getLogger(__name__)

PROTOCOL = "2025-03-26"
MAX_TOOLS = 60
MAX_TEXT = 8000
_TOOL_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,40}$")

PRESETS = {
    "huggingface": {
        "label": "Hugging Face",
        "endpoint": "https://huggingface.co/mcp",
        "issuer": "https://huggingface.co",
        "scope": "openid profile read-mcp read-repos jobs contribute-repos inference-api",
    }
}


class _RejectedError(Exception):
    pass


def statuses(project) -> list[dict[str, Any]]:
    saved = {item.name: item for item in project.mcp_connections.all()}
    return [_status(name, saved.get(name)) for name in PRESETS]


def status(project, provider: str) -> dict[str, Any]:
    _preset(provider)
    return _status(provider, project.mcp_connections.filter(name=provider).first())


def begin_authorization(project, user, provider: str, redirect_uri: str) -> str:
    preset = _preset(provider)
    redirect_uri = _callback(redirect_uri)
    try:
        registered = _register(preset, redirect_uri)
    except _RejectedError:
        logger.warning("mcp authorize failed provider=%s", provider)
        raise InputValidationError(f"{preset['label']} did not start sign-in") from None
    verifier = secrets.token_urlsafe(64)
    state = secrets.token_urlsafe(32)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=")
    with transaction.atomic():
        type(project).objects.select_for_update().get(pk=project.pk)
        McpAuthorization.objects.filter(project=project, user=user, provider=provider).delete()
        McpAuthorization.objects.filter(expires_at__lt=timezone.now()).delete()
        McpAuthorization.objects.create(
            state_hash=hashlib.sha256(state.encode()).hexdigest(),
            project=project,
            user=user,
            provider=provider,
            code_verifier=verifier,
            client_id=registered["client_id"],
            client_secret=registered["client_secret"],
            redirect_uri=redirect_uri,
            expires_at=timezone.now() + timedelta(minutes=10),
        )
    return f"{preset['issuer']}/oauth/authorize?" + urlencode(
        {
            "client_id": registered["client_id"],
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "code_challenge": challenge.decode(),
            "code_challenge_method": "S256",
            "state": state,
            "scope": preset["scope"],
            "resource": preset["endpoint"],
        }
    )


@transaction.atomic
def finish_authorization(state: str, code: str):
    digest = hashlib.sha256(state.encode()).hexdigest()
    pending = McpAuthorization.objects.select_related("project").filter(state_hash=digest).first()
    if pending is None:
        raise InputValidationError("Hugging Face sign-in expired. Connect again.")
    type(pending.project).objects.select_for_update().get(pk=pending.project_id)
    authorization = (
        McpAuthorization.objects.select_for_update()
        .select_related("project", "user")
        .filter(state_hash=digest)
        .first()
    )
    if authorization is None or authorization.expires_at <= timezone.now():
        raise InputValidationError("Hugging Face sign-in expired. Connect again.")
    project, user = authorization.project, authorization.user
    provider = authorization.provider
    verifier = authorization.code_verifier
    client_id = authorization.client_id
    client_secret = authorization.client_secret
    redirect_uri = authorization.redirect_uri
    authorization.delete()
    preset = _preset(provider)
    if not ProjectMembership.objects.filter(project=project, user=user).exists():
        raise InputValidationError("Project access is required to connect Hugging Face.")
    if not code:
        raise InputValidationError("Hugging Face connection was not approved.")
    try:
        issued = _exchange(preset, redirect_uri, client_id, client_secret, code, verifier)
        tools = _list_tools(preset["endpoint"], issued["token"])
    except _RejectedError:
        logger.warning("mcp finish failed provider=%s", provider)
        raise InputValidationError(f"{preset['label']} did not complete sign-in") from None
    McpConnection.objects.update_or_create(
        project=project,
        name=provider,
        defaults={
            "endpoint": preset["endpoint"],
            "token": issued["token"],
            "refresh_token": issued["refresh_token"],
            "oauth_client_id": client_id,
            "oauth_client_secret": client_secret,
            "token_expires_at": issued["token_expires_at"],
            "tools": tools,
            "connected_at": timezone.now(),
        },
    )
    return project


def disconnect(project, provider: str) -> dict[str, Any]:
    _preset(provider)
    project.mcp_connections.filter(name=provider).delete()
    McpAuthorization.objects.filter(project=project, provider=provider).delete()
    return _status(provider, None)


def set_enabled(project, provider: str, enabled: bool, tool: str | None = None) -> dict[str, Any]:
    _preset(provider)
    with transaction.atomic():
        connection = (
            McpConnection.objects.select_for_update().filter(project=project, name=provider).first()
        )
        if connection is None:
            raise InputValidationError("Connect the server first.")
        if tool is None:
            connection.enabled = enabled
            connection.save(update_fields=["enabled"])
        else:
            names = {item["name"] for item in connection.tools}
            if tool != "*" and tool not in names:
                raise InputValidationError("Select a tool on this server.")
            disabled = set(connection.disabled_tools)
            if tool == "*":
                disabled = set() if enabled else names
            elif enabled:
                disabled.discard(tool)
            else:
                disabled.add(tool)
            connection.disabled_tools = sorted(disabled)
            connection.save(update_fields=["disabled_tools"])
    return _status(provider, connection)


def connected(project, provider: str) -> bool:
    connection = project.mcp_connections.filter(name=provider).first()
    return connection is not None and bool(connection.token)


def credential(project, provider: str) -> str:
    """The connection's current access token, for a download the user approved."""
    connection = project.mcp_connections.filter(name=provider).first()
    try:
        if connection is None or not connection.token:
            raise _RejectedError
        return _fresh_token(connection)
    except _RejectedError:
        raise InputValidationError(
            f"{_preset(provider)['label']} is no longer connected. Reconnect it in Integrations."
        ) from None


def catalogue(project_id) -> list[dict[str, Any]]:
    """Function definitions for the model's tool list."""
    offered = []
    for connection in McpConnection.objects.filter(project_id=project_id).order_by("name"):
        if not connection.enabled:
            continue
        label = PRESETS.get(connection.name, {}).get("label", connection.name)
        for tool in connection.tools:
            if tool["name"] in connection.disabled_tools:
                continue
            schema = tool.get("input_schema")
            if not isinstance(schema, dict):
                schema = {"type": "object", "properties": {}}
            offered.append(
                {
                    "type": "function",
                    "function": {
                        "name": _qualified(connection.name, tool["name"]),
                        "description": f"{label}: {tool['description']}",
                        "parameters": schema,
                    },
                }
            )
    return offered


def names(project_id) -> list[str]:
    """Model-facing names of every stored tool in a project."""
    return [
        _qualified(connection.name, tool["name"])
        for connection in McpConnection.objects.filter(project_id=project_id, enabled=True).only(
            "name", "tools", "disabled_tools"
        )
        for tool in connection.tools
        if tool["name"] not in connection.disabled_tools
    ]


def binding(project_id, name: str):
    """The stored tool a model-facing name refers to, or None."""
    prefix, separator, remote = name.partition("__")
    if not separator or not _TOOL_NAME.match(remote):
        return None
    connection = (
        McpConnection.objects.filter(project_id=project_id, name=prefix, enabled=True)
        .only(
            "name",
            "endpoint",
            "token",
            "refresh_token",
            "oauth_client_id",
            "oauth_client_secret",
            "token_expires_at",
            "tools",
            "disabled_tools",
        )
        .first()
    )
    if connection is None:
        return None
    tool = next(
        (
            item
            for item in connection.tools
            if item["name"] == remote and remote not in connection.disabled_tools
        ),
        None,
    )
    if tool is None:
        return None
    return connection, remote


def argument_names(bound) -> set[str]:
    connection, remote = bound
    tool = next(item for item in connection.tools if item["name"] == remote)
    schema = tool.get("input_schema")
    properties = schema.get("properties") if isinstance(schema, dict) else None
    return set(properties) if isinstance(properties, dict) else set()


def call(bound, arguments: dict) -> dict[str, Any]:
    connection, remote = bound
    if not isinstance(arguments, dict):
        raise InputValidationError("Tool arguments must be an object")
    try:
        connection.refresh_from_db(fields=["enabled", "disabled_tools"])
    except McpConnection.DoesNotExist:
        raise InputValidationError("This MCP server is disconnected.") from None
    if not connection.enabled or remote in connection.disabled_tools:
        raise InputValidationError("This MCP tool is turned off.")
    try:
        result = _rpc(
            connection.endpoint,
            _fresh_token(connection),
            "tools/call",
            {"name": remote, "arguments": arguments},
        )
    except _RejectedError:
        logger.warning("mcp call failed connection=%s tool=%s", connection.name, remote)
        raise InputValidationError("The connected server did not complete this call") from None
    content = result.get("content") if isinstance(result, dict) else None
    blocks = []
    for block in content if isinstance(content, list) else []:
        if not isinstance(block, dict):
            continue
        text = block.get("text")
        blocks.append(
            {
                "type": str(block.get("type") or "text")[:40],
                "text": text[:MAX_TEXT] if isinstance(text, str) else "",
            }
        )
        if len(blocks) == 20:
            break
    return {
        "connection": connection.name,
        "tool": remote,
        "is_error": bool(result.get("isError")) if isinstance(result, dict) else False,
        "content": blocks,
    }


def _callback(uri: str) -> str:
    parts = urlsplit(uri)
    if (
        parts.scheme not in {"http", "https"}
        or not parts.hostname
        or parts.username
        or parts.password
        or parts.path != "/api/mcp-connections/callback/"
        or parts.query
        or parts.fragment
    ):
        raise InputValidationError("Hugging Face did not start sign-in")
    return uri


def _client_brand() -> dict[str, str]:
    origin = settings.FRONTEND_URL.rstrip("/")
    parts = urlsplit(origin)
    if (
        parts.scheme not in {"http", "https"}
        or not parts.hostname
        or parts.username
        or parts.password
        or parts.query
        or parts.fragment
        or parts.path not in {"", "/"}
    ):
        return {}
    return {"client_uri": origin, "logo_uri": f"{origin}/favicon.png"}


def _register(preset: dict[str, str], redirect_uri: str) -> dict[str, str]:
    try:
        response = httpx.post(
            f"{preset['issuer']}/oauth/register",
            json={
                "client_name": "Overmind",
                "redirect_uris": [redirect_uri],
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
                "token_endpoint_auth_method": "client_secret_post",
                "scope": preset["scope"],
                **_client_brand(),
            },
            timeout=15,
            follow_redirects=False,
        )
        response.raise_for_status()
        body = response.json()
    except (httpx.HTTPError, ValueError):
        raise _RejectedError from None
    client_id = body.get("client_id") if isinstance(body, dict) else None
    client_secret = body.get("client_secret") if isinstance(body, dict) else None
    if (
        not isinstance(client_id, str)
        or not client_id
        or len(client_id) > 255
        or not isinstance(client_secret, str)
        or not client_secret
        or len(client_secret) > 4096
        or any(char.isspace() for char in client_id + client_secret)
    ):
        raise _RejectedError
    return {"client_id": client_id, "client_secret": client_secret}


def _exchange(preset, redirect_uri, client_id, client_secret, code, verifier) -> dict[str, Any]:
    try:
        response = httpx.post(
            f"{preset['issuer']}/oauth/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
                "client_id": client_id,
                "client_secret": client_secret,
                "code_verifier": verifier,
                "resource": preset["endpoint"],
            },
            timeout=15,
            follow_redirects=False,
        )
        response.raise_for_status()
        body = response.json()
    except (httpx.HTTPError, ValueError):
        raise _RejectedError from None
    if not isinstance(body, dict):
        raise _RejectedError
    return _issued(body)


def _issued(body: dict) -> dict[str, Any]:
    access = body.get("access_token")
    refresh = body.get("refresh_token") or ""
    if (
        not isinstance(access, str)
        or not access
        or len(access) > 4096
        or any(char.isspace() for char in access)
        or not isinstance(refresh, str)
        or len(refresh) > 4096
        or any(char.isspace() for char in refresh)
    ):
        raise _RejectedError
    expires_in = body.get("expires_in")
    expires_at = None
    if (
        isinstance(expires_in, int)
        and not isinstance(expires_in, bool)
        and 0 < expires_in <= 2_592_000
    ):
        expires_at = timezone.now() + timedelta(seconds=expires_in)
    return {"token": access, "refresh_token": refresh, "token_expires_at": expires_at}


def _fresh_token(connection: McpConnection) -> str:
    expiry = connection.token_expires_at
    if (
        expiry is None
        or expiry > timezone.now() + timedelta(seconds=30)
        or not connection.refresh_token
        or not connection.oauth_client_id
    ):
        return connection.token
    preset = _preset(connection.name)
    try:
        response = httpx.post(
            f"{preset['issuer']}/oauth/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": connection.refresh_token,
                "client_id": connection.oauth_client_id,
                "client_secret": connection.oauth_client_secret,
                "resource": preset["endpoint"],
            },
            timeout=15,
            follow_redirects=False,
        )
        response.raise_for_status()
        body = response.json()
        if not isinstance(body, dict):
            raise _RejectedError
        issued = _issued(body)
    except (httpx.HTTPError, ValueError, _RejectedError):
        raise _RejectedError from None
    connection.token = issued["token"]
    if issued["refresh_token"]:
        connection.refresh_token = issued["refresh_token"]
    connection.token_expires_at = issued["token_expires_at"]
    connection.save(update_fields=["token", "refresh_token", "token_expires_at"])
    return connection.token


def _preset(provider: str) -> dict[str, str]:
    try:
        return PRESETS[provider]
    except KeyError:
        raise InputValidationError("Select a supported connection") from None


def _status(provider: str, connection: McpConnection | None) -> dict[str, Any]:
    preset = PRESETS[provider]
    tools = connection.tools if connection is not None else []
    return {
        "provider": provider,
        "label": preset["label"],
        "connected": connection is not None,
        "enabled": connection.enabled if connection is not None else False,
        "tool_count": len(tools),
        "tools": [
            {
                "name": tool["name"],
                "description": tool["description"],
                "enabled": tool["name"] not in connection.disabled_tools,
            }
            for tool in tools
        ],
    }


def _qualified(provider: str, tool: str) -> str:
    return f"{provider}__{tool}"


def _list_tools(endpoint: str, token: str) -> list[dict[str, Any]]:
    result = _rpc(endpoint, token, "tools/list", {})
    listed = result.get("tools") if isinstance(result, dict) else None
    if not isinstance(listed, list):
        raise _RejectedError
    tools = []
    for item in listed:
        if not isinstance(item, dict) or not _TOOL_NAME.match(str(item.get("name") or "")):
            continue
        schema = item.get("inputSchema")
        if not isinstance(schema, dict):
            schema = {"type": "object", "properties": {}}
        elif schema.get("type") != "object":
            schema = {**schema, "type": "object"}
        description = item.get("description")
        tools.append(
            {
                "name": item["name"],
                "description": description.strip()[:1024]
                if isinstance(description, str) and description.strip()
                else item["name"],
                "input_schema": schema,
            }
        )
        if len(tools) == MAX_TOOLS:
            break
    return tools


def _rpc(endpoint: str, token: str, method: str, params: dict) -> dict[str, Any]:
    with httpx.Client(timeout=20) as client:
        opened = _post(
            client,
            endpoint,
            token,
            "initialize",
            {
                "protocolVersion": PROTOCOL,
                "capabilities": {},
                "clientInfo": {"name": "overmind", "version": "1"},
            },
        )
        _post(
            client,
            endpoint,
            token,
            "notifications/initialized",
            None,
            session=opened["session"],
            notify=True,
        )
        completed = _post(client, endpoint, token, method, params, session=opened["session"])
    result = completed["result"]
    if not isinstance(result, dict):
        raise _RejectedError
    return result


def _post(client, endpoint, token, method, params, *, session=None, notify=False) -> dict[str, Any]:
    message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
    if notify:
        if params is not None:
            message["params"] = params
    else:
        message["id"] = 1 if method == "initialize" else 2
        message["params"] = params or {}
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
        "MCP-Protocol-Version": PROTOCOL,
    }
    if session:
        headers["Mcp-Session-Id"] = session
    try:
        response = client.post(endpoint, json=message, headers=headers)
    except httpx.HTTPError:
        raise _RejectedError from None
    if response.status_code >= 400:
        raise _RejectedError
    if notify:
        return {}
    body = _body(response)
    if not isinstance(body, dict) or body.get("error") or "result" not in body:
        raise _RejectedError
    return {"result": body["result"], "session": response.headers.get("mcp-session-id")}


def _body(response: httpx.Response) -> Any:
    content_type = response.headers.get("content-type", "")
    if "text/event-stream" in content_type:
        for line in reversed(response.text.splitlines()):
            if line.startswith("data:"):
                data = line[5:].strip()
                if data and data != "[DONE]":
                    try:
                        return json.loads(data)
                    except ValueError:
                        raise _RejectedError from None
        raise _RejectedError
    try:
        return response.json()
    except ValueError:
        raise _RejectedError from None
