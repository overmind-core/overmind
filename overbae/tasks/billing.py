from decimal import Decimal

import httpx
from procrastinate import RetryStrategy

from overbae.jobs import task


class NotPricedError(Exception):
    """The provider has not priced the generation yet."""


@task(
    "background",
    retry=RetryStrategy(
        max_attempts=12, linear_wait=60, retry_exceptions=[NotPricedError, httpx.HTTPError]
    ),
)
def price_generation(cause, generation, model, cost, usage):
    """Charge an OpenRouter generation at its cost, looked up once the provider priced it."""
    # Lazy: services import tasks.
    from overbae.services import model_meter
    from overbae.services.billing_ledger import Cause

    priced = Decimal(cost) if cost is not None else model_meter.generation_cost(generation)
    if priced is None:
        raise NotPricedError(generation)
    model_meter.charge_generation(Cause(**cause), generation, priced, model, usage)
