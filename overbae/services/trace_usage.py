import math

from overbae.models import Span


def _first_float(attrs: dict, *keys: str) -> float | None:
    for key in keys:
        raw = attrs.get(key)
        if raw in (None, ""):
            continue
        try:
            value = float(raw)
        except (TypeError, ValueError, OverflowError):
            continue
        if math.isfinite(value):
            return value
    return None


def span_total_tokens(attrs: dict | None) -> int | None:
    """Key precedence mirrors the frontend ``transformSpan`` and ``overmind_attrs.py``
    so a list row and the trace-detail view agree; ``gen_ai.*`` / ``llm.usage.*``
    are connector fallbacks."""
    if not attrs:
        return None

    reported = _first_float(
        attrs,
        "genai.total_tokens",
        "genai.usage.total_tokens",
        "llm.usage.total_tokens",
        "gen_ai.usage.total_tokens",
    )
    if reported is not None:
        return int(round(reported))

    prompt = _first_float(
        attrs, "genai.prompt_tokens", "genai.usage.prompt_tokens", "gen_ai.usage.input_tokens"
    )
    completion = _first_float(
        attrs,
        "genai.completion_tokens",
        "genai.usage.completion_tokens",
        "gen_ai.usage.output_tokens",
    )
    total = (prompt or 0.0) + (completion or 0.0)
    return int(round(total)) if prompt is not None or completion is not None else None


def span_model(attrs: dict | None) -> str | None:
    """Precedence mirrors ``eval.chatml.MODEL_KEYS``; ``None``, never a fabricated
    value, when absent."""
    if not attrs:
        return None
    for key in (
        "genai.model",
        "gen_ai.request.model",
        "gen_ai.response.model",
        "genai.response.model",
        "llm.model",
        "model",
    ):
        raw = attrs.get(key)
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return None


def span_cache_read_tokens(attrs: dict | None) -> int | None:
    """Never folded into ``total_tokens`` (docs/tracing-attributes.md §3);
    ``None``, never a fabricated ``0``, when unreported."""
    if not attrs:
        return None
    value = _first_float(attrs, "genai.cache_read_tokens")
    return int(round(value)) if value is not None else None


def span_total_cost(attrs: dict | None) -> float | None:
    """Keys mirror ``TraceFilter._numeric_expr_llm_cost`` so a row's value matches
    what cost filters threshold against."""
    if not attrs:
        return None
    return _first_float(
        attrs, "cost", "response_cost", "gen_ai.usage.cost", "genai.cost", "overmind.cost"
    )


def _spans_with_usage(*, project_ids, **field_in):
    return Span.objects.filter(project_id__in=project_ids, usage__isnull=False, **field_in)


def _usage_values(queryset, group_field: str):
    return queryset.order_by("start_time_ns").values_list(
        group_field,
        "span_id",
        "parent_span_id",
        "trace_id",
        "scope_name",
        "start_time_ns",
        "end_time_ns",
        "usage",
    )


def _leaf_usage_rows(rows) -> list[tuple]:
    """Count nested instrumentation at the leaf. Independent context chains need a
    shared provider response ID: overlapping time and equal usage do not identify a call."""
    entries = list(rows)
    child_parents = {(e[0], e[2]) for e in entries if e[2]}
    kept = [e for e in entries if (e[0], e[1]) not in child_parents]

    twins: dict[tuple, list[tuple[int, tuple]]] = {}
    solo: list[tuple[int, tuple]] = []
    for idx, entry in enumerate(kept):
        group, _sid, _parent, trace, scope, _start, _end, attrs = entry
        response_id = attrs.get("gen_ai.response.id")
        if isinstance(response_id, str) and response_id and scope:
            twins.setdefault((group, trace, response_id), []).append((idx, entry))
        else:
            solo.append((idx, entry))

    def _richness(entry) -> tuple:
        attrs = entry[7]
        start, end = entry[5] or 0, entry[6] or 0
        return (
            span_total_cost(attrs) is None,
            span_model(attrs) is None,
            end - start,
        )

    surviving = list(solo)
    for bucket in twins.values():
        keep: list[tuple[int, tuple]] = []
        for idx, entry in sorted(bucket, key=lambda pair: _richness(pair[1])):
            scope, start, end = entry[4], entry[5] or 0, entry[6] or 0
            if any(k[4] != scope and start < (k[6] or 0) and (k[5] or 0) < end for _i, k in keep):
                continue
            keep.append((idx, entry))
        surviving.extend(keep)

    surviving.sort(key=lambda pair: pair[0])
    return [entry for _idx, entry in surviving]


def trace_usage_totals(project_ids, trace_ids: list[str]) -> dict[str, dict]:
    """Summed across ALL spans in one query: usage lives on child LLM spans, not
    the root. ``None`` (never a fabricated ``0``) when no span reported a metric;
    ``cache_read_tokens`` is never folded into ``total_tokens``."""
    totals: dict[str, dict] = {}
    if not trace_ids:
        return totals

    # Ordered so the picked ``model`` is the earliest span's, not DB row order.
    rows = _leaf_usage_rows(
        _usage_values(
            _spans_with_usage(project_ids=project_ids, trace_id__in=trace_ids),
            "trace_id",
        )
    )
    for trace_id, _sid, _parent, _trace, _scope, _start, _end, attrs in rows:
        bucket = totals.setdefault(
            trace_id,
            {"total_tokens": None, "total_cost": None, "cache_read_tokens": None, "model": None},
        )
        tokens = span_total_tokens(attrs)
        if tokens is not None:
            bucket["total_tokens"] = (bucket["total_tokens"] or 0) + tokens
        cost = span_total_cost(attrs)
        if cost is not None:
            bucket["total_cost"] = round((bucket["total_cost"] or 0.0) + cost, 6)
        cache_read = span_cache_read_tokens(attrs)
        if cache_read is not None:
            bucket["cache_read_tokens"] = (bucket["cache_read_tokens"] or 0) + cache_read
        if bucket["model"] is None:
            bucket["model"] = span_model(attrs)
    return totals


def conversation_usage_totals(project_ids, conversation_ids: list) -> dict:
    """Same rules as :func:`trace_usage_totals`, keyed by ``conversation_id`` —
    one query per page."""
    totals: dict = {}
    if not conversation_ids:
        return totals

    rows = _leaf_usage_rows(
        _usage_values(
            _spans_with_usage(project_ids=project_ids, conversation_id__in=conversation_ids),
            "conversation_id",
        )
    )
    for conversation_id, _sid, _parent, _trace, _scope, _start, _end, attrs in rows:
        bucket = totals.setdefault(
            conversation_id,
            {"total_tokens": None, "total_cost": None, "model": None},
        )
        tokens = span_total_tokens(attrs)
        if tokens is not None:
            bucket["total_tokens"] = (bucket["total_tokens"] or 0) + tokens
        cost = span_total_cost(attrs)
        if cost is not None:
            bucket["total_cost"] = round((bucket["total_cost"] or 0.0) + cost, 6)
        if bucket["model"] is None:
            bucket["model"] = span_model(attrs)
    return totals


def trace_receipt(spans: list[Span]) -> list[dict]:
    """Receipt rows use the same retained calls as the list and detail totals."""

    def tokens(attrs: dict, *keys: str) -> int | None:
        value = _first_float(attrs, *keys)
        return int(round(value)) if value is not None else None

    by_id = {span.span_id: span for span in spans}
    rows = _leaf_usage_rows(
        (
            span.trace_id,
            span.span_id,
            span.parent_span_id,
            span.trace_id,
            span.scope_name,
            span.start_time_ns,
            span.end_time_ns,
            span.usage,
        )
        for span in sorted(spans, key=lambda span: span.start_time_ns)
        if span.usage is not None
    )
    receipt = []
    for _group, sid, _parent, _trace, _scope, _start, _end, usage in rows:
        span = by_id[sid]
        attrs = span.attributes or {}

        row = {
            "span_id": sid,
            "name": span.name,
            "model": span_model(usage),
            "total_tokens": span_total_tokens(usage),
            "total_cost": span_total_cost(usage),
            "input_tokens": tokens(
                attrs,
                "genai.prompt_tokens",
                "genai.usage.prompt_tokens",
                "gen_ai.usage.input_tokens",
            ),
            "output_tokens": tokens(
                attrs,
                "genai.completion_tokens",
                "genai.usage.completion_tokens",
                "gen_ai.usage.output_tokens",
            ),
            "cache_read_tokens": span_cache_read_tokens(usage),
            "cache_write_tokens": tokens(
                attrs,
                "genai.cache_write_tokens",
                "gen_ai.usage.cache_creation.input_tokens",
                "gen_ai.usage.cache_write.input_tokens",
            ),
            "reasoning_tokens": tokens(
                attrs,
                "genai.reasoning_tokens",
                "gen_ai.usage.reasoning_tokens",
                "gen_ai.usage.output_tokens.reasoning",
                "llm.token_count.completion_details.reasoning",
            ),
        }
        if span.span_type == "llm_call" or any(
            row[key] is not None for key in ("total_tokens", "total_cost", "cache_read_tokens")
        ):
            receipt.append(row)
    return receipt
