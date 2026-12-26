import hashlib
import json
import logging
from typing import Any

logger = logging.getLogger(__name__)


def fingerprint(value: Any) -> str:
    """The sha256 of a JSON value written canonically: equal values hash equal."""
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode()).hexdigest()


def safe_int(val, default: int = 0) -> int:
    try:
        return int(float(val))
    except (TypeError, ValueError, OverflowError):
        return default


def safe_json(val) -> Any:
    """JSON-decode a string; malformed input becomes ``{"raw": val}``."""
    if val is None:
        return None
    if isinstance(val, str):
        try:
            return json.loads(val)
        except (json.JSONDecodeError, ValueError):
            return {"raw": val}
    return val
