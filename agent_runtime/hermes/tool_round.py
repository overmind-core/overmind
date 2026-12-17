"""Hermes Agent tool round, adapted from NousResearch/hermes-agent 3b2f9711 (MIT, see LICENSE)."""

import hashlib
import json
import logging
import re
from collections.abc import Iterable
from contextlib import suppress
from dataclasses import dataclass
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker
from jsonschema.exceptions import ValidationError as SchemaValidationError

logger = logging.getLogger(__name__)


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: str

    parameters: dict | None = None
    error: dict | None = None
    type = "function"
    function = property(lambda self: self)


def _tc_field(tc: Any, key: str) -> Any:
    """Read ``key`` from a tool-call entry that may be a dict or an SDK object."""
    return tc.get(key) if isinstance(tc, dict) else getattr(tc, key, None)


def _tc_set(tc: Any, key: str, value: Any) -> None:
    tc.__setitem__(key, value) if isinstance(tc, dict) else setattr(tc, key, value)


def deterministic_call_id(fn_name: str, arguments: str, index: int = 0) -> str:
    """Deterministic call_id fallback when the API omits one (random ids would break caching)."""
    seed = f"{fn_name}:{arguments}:{index}"
    return f"call_{hashlib.sha256(seed.encode('utf-8', errors='replace')).hexdigest()[:12]}"


def coalesce_tool_call_id(tc: Any) -> str:
    """Effective call id of a tool_call entry (dict or object); ``""`` when none. Codex Responses
    carry ``call_id`` (authoritative pairing key), Chat Completions ``id`` only, and bridge ids
    may be ``call_id|response_item_id``."""
    for raw in (_tc_field(tc, "call_id"), _tc_field(tc, "id")):
        value = raw.strip() if isinstance(raw, str) else ""
        if value:
            return value.split("|", 1)[0].strip() or value
    return ""


def uniquify_tool_call_ids(tool_calls: list, taken: Iterable[str] = ()) -> list:
    """Ensure every tool call in one assistant turn has an id no other call in the session has.

    Some providers reuse one id across a batch, and some name every call ``call_0`` turn after
    turn; the pre-API sanitizer then keeps only the first call/result pair per id, strict
    providers reject duplicates, and the desktop binds a tool card to the wrong call. ``taken``
    is the ids already in this session's history: they are never rewritten (prompt cache), so
    the incoming call is renamed instead. Collisions get a deterministic ``<id>_d<n>`` suffix
    (never uuid4 — cache-prefix stability). Mutates entries (SDK models / SimpleNamespace /
    dicts) in place. Blank ids are left for the deterministic fallback in
    ``build_assistant_message``.
    """
    seen: set = set(taken)
    for tc in tool_calls or []:
        # Same coalescing rule as coalesce_tool_call_id, tolerant of non-string ids.
        raw = _tc_field(tc, "call_id") or _tc_field(tc, "id") or ""
        raw = raw.strip() if isinstance(raw, str) else ""
        # Composite Responses ids ("call_x|fc_y") collide on the call half — the pairing key.
        cid = raw.split("|", 1)[0]
        if not cid:
            continue
        if cid not in seen:
            seen.add(cid)
            continue
        # range is bounded: at most len(seen) suffixes can already be taken.
        new_id = next(f"{cid}_d{n}" for n in range(2, len(seen) + 3) if f"{cid}_d{n}" not in seen)
        seen.add(new_id)

        try:
            # Keep a composite id's response-item half so the provider's fc_/item id survives.
            old = _tc_field(tc, "id")
            _tc_set(
                tc,
                "id",
                f"{new_id}|{old.split('|', 1)[1]}"
                if isinstance(old, str) and "|" in old
                else new_id,
            )
            if _tc_field(tc, "call_id"):
                _tc_set(tc, "call_id", new_id)
        except Exception:
            logger.warning("Could not uniquify duplicate tool call id %s", cid)
            continue
        _fn_name = _tc_field(_tc_field(tc, "function"), "name") or "?"
        logger.warning(
            "Model reused tool call id %s; renamed the duplicate to %s (tool=%s) to keep call/result "
            "pairing lossless.",
            cid,
            new_id,
            _fn_name,
        )
    return tool_calls


_PROVIDER_TOOL_ID_PREFIXES = ("chatcmpl-tool-",)


def normalize_provider_tool_call_ids(tool_calls: list) -> list:
    """Rewrite known provider ids when a parallel batch would be rejected on replay.

    The digest is deterministic so persisted messages and prompt-cache prefixes remain
    stable. Composite Responses ids retain their response-item half.
    """
    if len(tool_calls or []) < 2:
        return tool_calls
    # Gate on the effective id serialization and result pairing use (stripped, blank call_id
    # falls back to id), not on raw fields.
    if not all(
        coalesce_tool_call_id(tc).startswith(_PROVIDER_TOOL_ID_PREFIXES) for tc in tool_calls
    ):
        return tool_calls
    logger.warning("Normalized provider-minted parallel tool-call ids for replay compatibility")
    for tc in tool_calls:
        # Rewrite each field's call half separately: ``id`` may carry the response-item
        # half while ``call_id`` is bare, and that half must survive.
        for key in ("id", "call_id"):
            value = _tc_field(tc, key)
            if not isinstance(value, str):
                continue
            primary, sep, item = value.strip().partition("|")
            primary = primary.strip()
            if not primary.startswith(_PROVIDER_TOOL_ID_PREFIXES):
                continue
            # surrogatepass: provider JSON can carry lone surrogates; strict utf-8 would raise,
            # and errors=replace would collapse distinct ids onto one digest.
            digest = hashlib.sha256(primary.encode("utf-8", "surrogatepass")).hexdigest()[:12]
            _set_provider_tool_id(tc, key, f"call_{digest}{sep}{item}")
    return tool_calls


def _set_provider_tool_id(tc: Any, key: str, value: str) -> None:
    # transports.types.ToolCall exposes call_id as a read-only view of provider_data;
    # write the backing value so id and call_id stay in agreement.
    if isinstance(getattr(type(tc), key, None), property) and isinstance(
        getattr(tc, "provider_data", None), dict
    ):
        tc.provider_data[key] = value
    else:
        _tc_set(tc, key, value)


def deduplicate_tool_calls(tool_calls: list) -> list:
    """Drop duplicate (tool_name, arguments) pairs in one turn (first wins). Valid JSON arguments are
    canonicalized so key order/whitespace can't evade dedup; returns the original list when nothing was removed."""
    seen, unique = set(), []
    for tc in tool_calls:
        arguments = tc.function.arguments
        with suppress(TypeError, ValueError):
            arguments = json.dumps(
                json.loads(arguments, object_pairs_hook=unique_object),
                separators=(",", ":"),
                sort_keys=True,
                allow_nan=False,
            )
        key = (tc.function.name, arguments)
        if key in seen:
            logger.warning("Removed duplicate tool call: %s", tc.function.name)
            continue
        seen.add(key)
        unique.append(tc)
    return unique if len(unique) < len(tool_calls) else tool_calls


def validate_tool_calls(tool_calls, *, taken=()):
    # Hermes turn_tool_validation validates and repairs identifiers before any call is staged.
    calls = []
    for index, raw in enumerate(tool_calls):
        raw = raw if isinstance(raw, dict) else {}
        fn = raw.get("function") if isinstance(raw.get("function"), dict) else {}
        name = fn.get("name")
        if (
            not isinstance(name, str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name)
            or raw.get("type", "function") != "function"
        ):
            name = "invalid_tool_call"
        arguments = fn.get("arguments")
        if arguments is None or isinstance(arguments, str) and not arguments.strip():
            arguments = "{}"
        elif not isinstance(arguments, str):
            arguments = json.dumps(arguments)
        identifier = coalesce_tool_call_id(raw) or deterministic_call_id(name, arguments, index)
        calls.append(ToolCall(identifier, name, arguments))
    normalize_provider_tool_call_ids(calls)
    uniquify_tool_call_ids(calls, taken=taken)
    return deduplicate_tool_calls(calls)


class InvalidDecisionError(ValueError):
    def __init__(self, code, field="/"):
        self.diagnostic = {"code": code, "field": field[:256]}
        super().__init__(f"Invalid decision: {code} at {self.diagnostic['field']}")


def unique_object(entries):
    value = {}
    for key, item in entries:
        if key in value:
            raise InvalidDecisionError("duplicate_json_property")
        value[key] = item
    return value


def prepare_tool_calls(tools, raw, *, taken=()):
    schemas = {tool["function"]["name"]: tool["function"]["parameters"] for tool in tools}

    def decode_call(name, arguments):
        if name not in schemas:
            raise InvalidDecisionError("unknown_tool", "/name")
        try:
            params = json.loads(arguments, object_pairs_hook=unique_object)
            json.dumps(params, allow_nan=False)
            Draft202012Validator(schemas[name], format_checker=FormatChecker()).validate(params)
        except SchemaValidationError as error:
            path = "/" + "/".join(
                str(item).replace("~", "~0").replace("/", "~1") for item in error.absolute_path
            )
            if error.validator == "required":
                path = (
                    path.rstrip("/")
                    + "/"
                    + next(key for key in error.schema["required"] if key not in error.instance)
                )
            raise InvalidDecisionError(str(error.validator), path) from error
        except InvalidDecisionError:
            raise
        except (TypeError, ValueError) as error:
            raise InvalidDecisionError("invalid_json") from error

        return params

    if not isinstance(raw, list) or not raw:
        raise InvalidDecisionError("missing_tool_calls")
    calls = validate_tool_calls(raw, taken=taken)
    for tc in calls:
        try:
            tc.parameters = decode_call(tc.name, tc.arguments)
        except InvalidDecisionError as error:
            tc.error = error.diagnostic
    return calls


def assistant_message(calls, content=None):
    return {
        "role": "assistant",
        "content": content,
        "tool_calls": [
            {
                "id": tc.id,
                "type": tc.type,
                "function": {"name": tc.function.name, "arguments": tc.function.arguments},
            }
            for tc in calls
        ],
    }


def make_tool_result_message(name, content, tool_call_id):
    return {"role": "tool", "name": name, "content": content, "tool_call_id": tool_call_id}
