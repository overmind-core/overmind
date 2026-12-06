"""Helpers kept for demo seeding. Live signals run in the collector."""

from __future__ import annotations

import hashlib


def group_key(span) -> str:
    return (
        f"conversation:{span.conversation_id}" if span.conversation_id else f"trace:{span.trace_id}"
    )


def dedupe_key(subscription, key: str, day: str) -> str:
    identity = subscription.pk or f"default:{subscription.project_id}:{subscription.signal_type}"
    raw = f"{identity}:{key}:{day}"
    return hashlib.sha256(raw.encode()).hexdigest()[:64]
