"""OpenRouter model catalog — server-side proxy with caching.

Fetches https://openrouter.ai/api/v1/models (public; the API key header is sent
when configured). Cached for an hour so the UI never rate-limits upstream.
"""

import logging
import math
import os

import requests
from django.core.cache import cache

from overbae.core import openai_costs
from overbae.core.model_registry import (
    OPENROUTER_MODEL_SLUGS,
    completion_provider,
    is_decision_model,
    normalize_model_name,
    openrouter_configured,
    pricing_slug,
)
from overbae.modal.model_registry import get_model_config_any_backend

logger = logging.getLogger(__name__)

OPENROUTER_MODELS_URL = "https://openrouter.ai/api/v1/models"
_CACHE_KEY = "openrouter_model_capabilities"
_CACHE_TTL_S = 3600
_FAILURE_CACHE_KEY = "openrouter_model_catalog_unavailable"
_FAILURE_TTL_S = 60
_REQUEST_TIMEOUT_S = 15

# Slugs that map 1:1 onto our curated BASE_MODELS / SUPPORTED_LLM_MODELS.
_CURATED_SLUGS = frozenset(OPENROUTER_MODEL_SLUGS.values())


def _per_million(raw: object) -> float | None:
    """OpenRouter prices are $-per-token strings; normalize to $/1M tokens."""
    try:
        value = float(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value) or value < 0:
        return None
    return round(value * 1_000_000, 6)


def _is_text_generation(entry: dict) -> bool:
    """True for chat-completion models — vision LLMs (image *input*, text
    output) pass; image/audio generators and embedding/rerank models do not.

    OpenRouter ships ``architecture.modality`` as a dict, as an arrow string
    (``text+image->text``), or as a legacy ``text+image`` string; entries
    missing the field predate it and are all chat LLMs.
    """
    arch = entry.get("architecture") or {}
    modality = arch.get("modality")
    if isinstance(modality, dict):
        output = modality.get("output")
        return bool(output) and "text" in output
    elif isinstance(modality, str):
        return "text" in modality.rsplit("->", 1)[-1].split("+")
    return "text" in (entry.get("modality") or "text").rsplit("->", 1)[-1].split("+")


def _trim_entry(entry: dict) -> dict | None:
    slug = entry.get("id") or ""
    if is_decision_model(slug):
        return None
    if not slug or "/" not in slug:
        return None
    if not _is_text_generation(entry):
        return None
    pricing = entry.get("pricing") or {}
    return {
        "id": slug,
        "hugging_face_id": entry.get("hugging_face_id") or "",
        "name": entry.get("name") or slug,
        "provider": slug.split("/", 1)[0],
        "context_length": entry.get("context_length"),
        "max_completion_tokens": (entry.get("top_provider") or {}).get("max_completion_tokens"),
        "supported_parameters": entry.get("supported_parameters") or [],
        "prompt_price": _per_million(pricing.get("prompt")),
        "completion_price": _per_million(pricing.get("completion")),
        "cache_read_price": _per_million(pricing.get("input_cache_read")),
        "curated": slug in _CURATED_SLUGS,
    }


def fetch_model_catalog() -> tuple[list[dict], bool]:
    """Return ``(models, upstream_available)``; never raises. On upstream failure the
    list is empty and ``upstream_available`` is False. A short failure cache
    avoids adding a catalog timeout to every evaluation request during an outage.
    """
    cached = cache.get(_CACHE_KEY)
    if cached is not None:
        return cached, True
    if cache.get(_FAILURE_CACHE_KEY):
        return [], False

    headers = {}
    api_key = os.environ.get("OPENROUTER_API_KEY")
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    try:
        response = requests.get(OPENROUTER_MODELS_URL, headers=headers, timeout=_REQUEST_TIMEOUT_S)
        response.raise_for_status()
        payload = response.json()
    except (requests.RequestException, ValueError) as exc:
        logger.warning("OpenRouter model catalog fetch failed: %s", exc)
        cache.set(_FAILURE_CACHE_KEY, True, _FAILURE_TTL_S)
        return [], False

    entries = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(entries, list):
        logger.warning("OpenRouter model catalog returned unexpected payload shape")
        cache.set(_FAILURE_CACHE_KEY, True, _FAILURE_TTL_S)
        return [], False

    models = sorted(
        (m for m in (_trim_entry(e) for e in entries if isinstance(e, dict)) if m),
        key=lambda m: m["id"],
    )
    cache.set(_CACHE_KEY, models, _CACHE_TTL_S)
    return models, True


def training_openrouter_match(
    model_id: str, *, catalog: tuple[list[dict], bool] | None = None
) -> dict:
    cfg = get_model_config_any_backend(model_id) or {}
    configured_id = cfg.get("openrouter_id") or OPENROUTER_MODEL_SLUGS.get(
        normalize_model_name(model_id)
    )
    models, available = catalog if catalog is not None else fetch_model_catalog()
    if not available:
        return {"openrouter_id": configured_id, "openrouter_status": "catalog_unavailable"}
    identities = {
        value.strip().casefold()
        for value in (
            model_id,
            cfg.get("id"),
            cfg.get("hf_model_id"),
            *(cfg.get("benchmark_hf_model_ids") or []),
        )
        if value
    }
    # Curated aliases bridge different provider names; other matches require exact identity.
    matches = [
        entry["id"]
        for entry in models
        if not entry["id"].endswith(":batch")
        and (
            entry["id"] == configured_id
            or entry["id"].casefold() in identities
            or str(entry.get("hugging_face_id") or "").casefold() in identities
        )
    ]
    matched_id = (
        min(matches, key=lambda slug: (slug != configured_id, ":" in slug, slug))
        if matches
        else None
    )
    return {
        "openrouter_id": matched_id or configured_id,
        "openrouter_status": "available" if matched_id else "not_listed",
    }


def resolve_training_openrouter_slug(model_id: str) -> str | None:
    if not openrouter_configured():
        return None
    match = training_openrouter_match(model_id)
    return match["openrouter_id"] if match["openrouter_status"] == "available" else None


def resolve_bare_openrouter_slug(model_name: str) -> str | None:
    """Canonical OpenRouter slug for a bare model name (no ``provider/`` prefix),
    or ``None`` when it cannot be resolved. Curated names win; otherwise the
    cached catalog is indexed by final path segment so base models like
    ``qwen3-8b`` resolve too.
    """
    name = normalize_model_name(model_name)
    if not name or "/" in name:
        return None
    if name in OPENROUTER_MODEL_SLUGS:
        return OPENROUTER_MODEL_SLUGS[name]
    models, upstream_available = fetch_model_catalog()
    if not upstream_available:
        return None
    by_last_segment: dict[str, str] = {}
    for entry in models:
        slug = entry.get("id") or ""
        by_last_segment.setdefault(slug.rsplit("/", 1)[-1], slug)
    return by_last_segment.get(name)


def estimate_cost(
    model_name: str,
    prompt_tokens: int | None,
    completion_tokens: int | None,
    cached_tokens: int | None = None,
) -> float | None:
    """USD estimate from the configured provider's pricing. ``None`` — an honest absence, never a
    fabricated ``0`` — when the model, the catalog or the price is missing. Catalog
    prices are $/1M tokens.

    ``cached_tokens`` is the share of ``prompt_tokens`` served from cache. It bills at
    the provider's cache-read rate, an order of magnitude under fresh input; charging
    it as fresh input overstates a long agent conversation several times over.
    """
    if completion_provider().name == "openai":
        quote = openai_costs.estimate(model_name, prompt_tokens, completion_tokens, cached_tokens)
        return quote["estimated_usd"] if quote else None
    slug = pricing_slug(model_name)
    if slug is None:
        return None
    models, upstream_available = fetch_model_catalog()
    if not upstream_available:
        return None
    entry = next((m for m in models if m["id"] == slug), None)
    if entry is None:
        return None
    prompt_price = entry.get("prompt_price")
    completion_price = entry.get("completion_price")
    if prompt_price is None and completion_price is None:
        return None
    cached = min(max(cached_tokens or 0, 0), prompt_tokens or 0)
    fresh = (prompt_tokens or 0) - cached
    # Without a published cache rate the cached share bills as fresh input.
    cache_price = entry.get("cache_read_price")
    if cache_price is None:
        cache_price = prompt_price
    cost = (
        fresh * (prompt_price or 0.0)
        + cached * (cache_price or 0.0)
        + (completion_tokens or 0) * (completion_price or 0.0)
    ) / 1_000_000
    return round(cost, 6)


def is_model_available(model_name: str) -> bool:
    """True when ``model_name`` resolves to a slug OpenRouter actually serves — checked
    at run creation rather than failing per-sample at execution.
    """
    slug = pricing_slug(model_name)
    if slug is None:
        return False
    models, upstream_available = fetch_model_catalog()
    if not upstream_available:
        return slug in _CURATED_SLUGS
    return any(m["id"] == slug for m in models)
