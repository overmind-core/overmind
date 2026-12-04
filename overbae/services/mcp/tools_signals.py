"""Project-scoped MCP tools for signal subscriptions on the collector."""

from __future__ import annotations

from asgiref.sync import sync_to_async

from overbae.services.entity_resolution import resolve_capability
from overbae.services.mcp.context import MCPContext
from overbae.services.mcp.contracts.signals import (
    ListSignalsInput,
    ListSignalsOutput,
    SetSignalSubscriptionInput,
    SetSignalSubscriptionOutput,
    SignalSubscriptionContract,
)
from overbae.services.mcp.errors import MCPError
from overbae.services.mcp.resources import resource_link
from overbae.services.otel_collector import (
    CollectorError,
    list_signal_catalog,
    list_signal_events,
    set_signal_subscription,
)

EVENTS_LINK_TITLE = "Signal events"


def _capability_slug(context: MCPContext, reference: str | None) -> str:
    if not reference:
        return ""
    capability, error = resolve_capability(context.project, reference)
    if capability is None:
        raise MCPError("capability_not_found", error or "The capability was not found.")
    return capability.slug


def _events_link() -> dict:
    return resource_link("signal-events", "", EVENTS_LINK_TITLE)


def _collector(call):
    try:
        return call()
    except CollectorError as exc:
        raise MCPError("collector_unavailable", str(exc)) from None


def _list_sync(payload: ListSignalsInput, context: MCPContext) -> ListSignalsOutput:
    service_name = _capability_slug(context, payload.capability)
    catalog = _collector(lambda: list_signal_catalog(context.project.id, service_name=service_name))
    events = _collector(lambda: list_signal_events(context.project.id, pageSize=1))
    subscriptions = catalog.get("subscriptions") or []
    by_type: dict[str, list[SignalSubscriptionContract]] = {}
    for subscription in subscriptions:
        signal_type = str(subscription.get("signalType") or "")
        scope = str(subscription.get("serviceName") or "")
        if service_name and scope not in ("", service_name):
            continue
        by_type.setdefault(signal_type, []).append(
            SignalSubscriptionContract(
                id=f"{scope}:{signal_type}",
                capability=scope or None,
                enabled=bool(subscription.get("enabled")),
                config=subscription.get("config") or {},
            )
        )
    entries = []
    for item in catalog.get("items") or []:
        signal_type = str(item.get("signalType") or "")
        overrides = by_type.get(signal_type, [])
        entries.append(
            {
                "signal_type": signal_type,
                "description": str(item.get("description") or item.get("title") or signal_type),
                "params": item.get("defaultParams") or {},
                "default_enabled": bool(item.get("defaultEnabled")),
                "enabled": bool(item.get("enabled")),
                "subscriptions": overrides[:20],
            }
        )
    entries = entries[:50]
    enabled = sum(bool(entry["enabled"]) for entry in entries)
    return ListSignalsOutput(
        summary=f"{len(entries)} signals, {enabled} enabled.",
        signals=entries,
        unseen_events=int(events.get("unseenCount") or 0),
        resource_links=[_events_link()],
    )


def _set_sync(
    payload: SetSignalSubscriptionInput, context: MCPContext
) -> SetSignalSubscriptionOutput:
    service_name = _capability_slug(context, payload.capability)
    result = _collector(
        lambda: set_signal_subscription(
            context.project.id,
            signal_type=payload.signal_type,
            enabled_flag=payload.enabled,
            service_name=service_name,
            config=payload.config,
        )
    )
    subscription = result.get("subscription") or {}
    scope = str(subscription.get("serviceName") or service_name)
    signal_type = str(subscription.get("signalType") or payload.signal_type)
    enabled = bool(subscription.get("enabled", payload.enabled))
    return SetSignalSubscriptionOutput(
        summary=f"{signal_type} {'enabled' if enabled else 'disabled'}.",
        status="updated",
        subscription=SignalSubscriptionContract(
            id=f"{scope}:{signal_type}",
            capability=scope or None,
            enabled=enabled,
            config=subscription.get("config") or payload.config,
        ),
        signal_type=signal_type,
        resource_links=[_events_link()],
    )


def _async_handler(function):
    async def handler(payload, context):
        return await sync_to_async(function, thread_sensitive=True)(payload, context)

    return handler


def register_signal_tools(catalog) -> None:
    from overbae.services.mcp.catalog import ToolDefinition

    catalog.register(
        ToolDefinition(
            name="list_signals",
            title="List signals",
            description="List automatic signal checks, effective enabled state, defaults and "
            "project/capability overrides, plus the unseen event count. Deterministic checks "
            "run by default. Read events at overmind://signal-events.",
            input_model=ListSignalsInput,
            output_model=ListSignalsOutput,
            read_only=True,
            idempotent=True,
            open_world=False,
            required_scopes=frozenset({"overmind:read"}),
            cost_class="free",
            async_mode="sync",
        ),
        _async_handler(_list_sync),
    )
    catalog.register(
        ToolDefinition(
            name="set_signal_subscription",
            title="Set signal subscription",
            description="Override one signal for the project or one capability. Capability settings "
            "use the capability slug as the collector service scope.",
            input_model=SetSignalSubscriptionInput,
            output_model=SetSignalSubscriptionOutput,
            read_only=False,
            idempotent=True,
            open_world=False,
            required_scopes=frozenset({"overmind:observability:write"}),
            cost_class="free",
            async_mode="sync",
        ),
        _async_handler(_set_sync),
    )
