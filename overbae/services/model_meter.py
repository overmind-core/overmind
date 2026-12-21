"""The one meter for OpenRouter. Every request the provider answered is charged at what it
billed (`usage.cost`), keyed by its generation id, to the cause the caller set with
`billed`. A generation whose cost did not arrive, as when a stream was cut, is priced later
from `/generation`. A request with no cause is our cost: it is logged, never charged to
anyone."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from decimal import Decimal
from typing import Any

import httpx
from django.conf import settings
from django.db import connection, connections

from overbae.core.model_registry import OPENROUTER_BASE_URL
from overbae.jobs import enqueue
from overbae.services.billing_ledger import Cause, charge

logger = logging.getLogger(__name__)

_CAUSE: ContextVar[Cause | None] = ContextVar("billing_cause", default=None)


@contextmanager
def billed(found: Cause) -> Iterator[Cause]:
    """Charge the model calls made inside the block, in this thread and the tasks and
    threads it starts with its context, to ``found``."""
    token = _CAUSE.set(found)
    try:
        yield found
    finally:
        _CAUSE.reset(token)


def current() -> Cause | None:
    return _CAUSE.get()


def carried(fn: Callable[..., Any], found: Cause | None = None) -> Callable[..., Any]:
    """``fn`` with this context's cause, or ``found``, for a thread pool, which starts its
    threads without it."""
    context = copy_context()

    def run(*args, **kwargs):
        if found is None:
            return fn(*args, **kwargs)
        with billed(found):
            return fn(*args, **kwargs)

    return lambda *args, **kwargs: context.run(run, *args, **kwargs)


def _cost(value: Any) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, int | float | str | Decimal):
        return None
    try:
        cost = Decimal(str(value))
    except ArithmeticError:
        return None
    return cost if cost.is_finite() and cost >= 0 else None


def settle(
    generation: str | None,
    cost: Any,
    *,
    model: str,
    prompt_tokens: int | None = None,
    completion_tokens: int | None = None,
    found: Cause | None = None,
) -> None:
    """Charge one answered OpenRouter request. Never raises: the provider has billed it,
    and the caller's work goes on."""
    found = found or _CAUSE.get()
    if not generation:
        logger.warning("OpenRouter answer without a generation id for model %s", model)
        return
    if found is None:
        logger.warning("OpenRouter generation without a billing cause: %s", generation)
        return
    usage = {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens}
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        _charge(found, generation, _cost(cost), model, usage)
    else:
        # An event loop may not wait for the database.
        loop.run_in_executor(None, _charge_on_thread, found, generation, _cost(cost), model, usage)


def _charge_on_thread(*charge) -> None:
    try:
        _charge(*charge)
    finally:
        connections.close_all()


def _charge(found: Cause, generation: str, priced: Decimal | None, model: str, usage) -> None:
    """Never raises: a failed charge must not lose the answer it pays for."""
    try:
        if priced is not None:
            charge_generation(found, generation, priced, model, usage)
            return
    except Exception:
        logger.warning(
            "Charging OpenRouter generation %s failed; it is retried", generation, exc_info=True
        )
        # It may have failed because this thread's connection was dropped. A caller's open
        # transaction stays: closing its connection would undo the caller's own writes.
        if not connection.in_atomic_block:
            connection.close()
    # Lazy: tasks import services.
    from overbae.tasks.billing import price_generation

    cost = None if priced is None else str(priced)
    try:
        enqueue(price_generation, found.as_dict(), generation, model, cost, usage)
    except Exception:
        logger.warning("OpenRouter generation charge is lost: %s", generation, exc_info=True)


def charge_generation(
    found: Cause, generation: str, cost: Decimal, model: str, usage: dict[str, Any]
) -> None:
    charge(
        found,
        cost,
        key=f"openrouter:{generation}",
        resource=f"openrouter {model}",
        quantity=Decimal(1),
        unit="generation",
        unit_usd=cost,
        provider_ref=generation,
        metadata={key: value for key, value in usage.items() if value is not None},
    )


def generation_cost(generation: str) -> Decimal | None:
    """What OpenRouter billed for a generation; None while it has not priced it yet."""
    response = httpx.get(
        f"{OPENROUTER_BASE_URL}/generation",
        params={"id": generation},
        headers={"Authorization": f"Bearer {settings.OPENROUTER_API_KEY}"},
        timeout=30,
    )
    if response.status_code == 404:
        return None
    response.raise_for_status()
    return _cost(response.json()["data"].get("total_cost"))
