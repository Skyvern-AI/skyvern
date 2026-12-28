SECRET_HEADER_MASK = "***"


def mask_header_values(headers: dict[str, str] | None) -> dict[str, str] | None:
    """Replace every value in a header dict with ``SECRET_HEADER_MASK``.

    Used by Pydantic ``field_serializer`` hooks on ``cdp_connect_headers`` so that
    API responses never echo browser-provider credentials (e.g. ``x-api-key``)
    back to clients polling status endpoints. The serializer fires on
    ``model_dump``/JSON serialization only, so internal attribute access still
    returns the raw value used for the CDP handshake.
    """
    if not headers:
        return headers
    # An empty value hides nothing, and masking it would make a header left blank on purpose look saved.
    return {k: "" if v == "" else SECRET_HEADER_MASK for k, v in headers.items()}


def merge_masked_headers(
    new_headers: dict[str, str] | None,
    stored_headers: dict[str, str] | None,
) -> dict[str, str] | None:
    """Resolve ``SECRET_HEADER_MASK`` entries in ``new_headers`` against ``stored_headers`` per-key.

    Masked entries fall back to the stored value (preserving credentials on round-trip)
    or are dropped when no stored value exists; non-masked entries pass through verbatim.
    Returns ``None`` only when ``new_headers`` is ``None`` so callers can distinguish
    "field omitted" from an explicit empty/cleared dict.
    """
    if new_headers is None:
        return None
    stored = stored_headers or {}
    merged: dict[str, str] = {}
    for key, value in new_headers.items():
        if value == SECRET_HEADER_MASK:
            if key in stored:
                merged[key] = stored[key]
            continue
        merged[key] = value
    return merged


class UnresolvedMaskedHeader(ValueError):
    def __init__(self, field_name: str, key: str) -> None:
        self.field_name = field_name
        self.key = key
        super().__init__(f"{field_name} value for {key} is masked ({SECRET_HEADER_MASK}); send the real value")


def resolve_masked_headers(
    new_headers: dict[str, str] | None,
    stored_headers: dict[str, str] | None,
    *,
    field_name: str,
) -> dict[str, str] | None:
    """Like ``merge_masked_headers`` but raises ``UnresolvedMaskedHeader`` for a masked key with no stored value."""
    stored = stored_headers or {}
    for key, value in (new_headers or {}).items():
        if value == SECRET_HEADER_MASK and key not in stored:
            raise UnresolvedMaskedHeader(field_name, key)
    return merge_masked_headers(new_headers, stored_headers)
