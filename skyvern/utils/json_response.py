import dataclasses
import json
import math
from datetime import date, datetime, time
from enum import Enum
from typing import Any
from uuid import UUID

from fastapi.responses import JSONResponse


def _encode_value(value: Any) -> Any:
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, UUID):
        return str(value)
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return dataclasses.asdict(value)
    tolist = getattr(value, "tolist", None)
    if callable(tolist):
        return tolist()
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def _encode_key(key: Any) -> Any:
    if key is None or isinstance(key, (str, bool, int, float)):
        return key
    encoded = _encode_value(key)
    return encoded if isinstance(encoded, str) else str(encoded)


def _normalize(value: Any) -> Any:
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {_encode_key(key): _normalize(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_normalize(item) for item in value]
    try:
        encoded = _encode_value(value)
    except TypeError:
        return value
    return _normalize(encoded)


def dumps_compact_json(content: Any) -> bytes:
    """Serialize like FastAPI's ORJSONResponse did: compact UTF-8, NaN and infinity as null, non-string keys allowed."""
    try:
        text = json.dumps(content, ensure_ascii=False, allow_nan=False, separators=(",", ":"), default=_encode_value)
    except (TypeError, ValueError):
        # The slow path handles what the C encoder rejects: non-finite floats and keys such as datetimes or UUIDs.
        text = json.dumps(
            _normalize(content), ensure_ascii=False, allow_nan=False, separators=(",", ":"), default=_encode_value
        )
    return text.encode("utf-8")


class CompactJSONResponse(JSONResponse):
    def render(self, content: Any) -> bytes:
        return dumps_compact_json(content)
