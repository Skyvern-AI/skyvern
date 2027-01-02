"""Field-name redaction shared by the request-logging middleware and the log processors.

Deliberately free of web-framework imports: ``forge_log`` runs this on every log
record, and starlette ships only in the ``local``/``server`` extras, so importing
it from here would break logging on a core ``pip install skyvern``.

Public surface (imported by ``forge_log``, ``request_logging`` and the copilot
modules): ``REDACTED``, ``SENSITIVE_FIELDS``,
``is_sensitive_key``, ``strip_artifact_url_query``, ``redact_bearer_tokens_in_text``,
``redact_sensitive_fields``, ``llm_response_log_metadata``, ``is_proxy_observability_key``,
``register_proxy_observability_renderer`` and ``redact_proxy_observability_value``.
``ProxyObservabilityField`` and ``RedactedProxyLogValue`` are defined in
``skyvern.schemas.proxy_pinning``.
"""

from __future__ import annotations

import json
import re
import typing
from collections.abc import Mapping
from urllib.parse import quote, unquote_plus, urlsplit, urlunsplit

from pydantic import BaseModel

from skyvern.schemas.proxy_pinning import (
    ProxyObservabilityField,
    RedactedProxyLogValue,
    render_proxy_observability_value,
)
from skyvern.utils.action_redaction import redact_action_payload_for_log

REDACTED = "****"

# Headers that carry a credential: a log field with one of these names is masked.
# The request log keeps only the headers in ``request_logging._LOGGED_HEADERS``.
SENSITIVE_HEADERS = {
    "authorization",
    "proxy-authorization",
    "cookie",
    "set-cookie",
    "x-api-key",
    "x-marketplace-api-key",
    "sec-websocket-protocol",
    "x-posthog-attribution",
    "x-copilot-credential-recovery-token",
    "x-ember-credential-recovery-token",
    "x-skyvern-signature",
    "x-skyvern-sms-token",
    "stripe-signature",
    "svix-id",
    "svix-timestamp",
    "svix-signature",
    "x-drive-resource-key",
}

# Exact field names that are always redacted.  Use a set for O(1) lookup
# instead of regex substring matching to avoid false positives like
# credential_id, author, page_token, etc.  SENSITIVE_HEADERS is folded in so a
# name classified as a credential header cannot be missed when the same header
# dict arrives as a log kwarg instead of through the middleware.
SENSITIVE_FIELDS: set[str] = {
    "password",
    "secret",
    "token",
    "inbound_token",
    "credential_recovery_token",
    "resume_token",
    "api_key",
    "apikey",
    "api-key",
    "credential",
    "access_key",
    "private_key",
    "auth",
    "authorization",
    "extra_http_headers",
    "cdp_connect_headers",
    "secret_key",
    "totp",
    "cached_totp",
    "otp",
    "one_time_code",
    "one_time_password",
    "mfa_code",
    "verification_code",
    "totp_identifier",
    "totp_url",
    "totp_secret",
    "client_secret",
    "access_token",
    "refresh_token",
    # Masks only billing_details, payment_method_details and receipt_email, wherever they nest. Card blocks and
    # invoice or checkout customer fields are not covered; the webhook handler's identifier-only log lines protect them.
    "billing_details",
    "payment_method_details",
    "receipt_email",
    "skip_senders",
} | SENSITIVE_HEADERS

_PROXY_OBSERVABILITY_FIELDS = {field.value: field for field in ProxyObservabilityField}
_PROXY_OBSERVABILITY_SUFFIXES = tuple((f"_{field.value}", field) for field in ProxyObservabilityField)
_proxy_observability_renderer: typing.Callable[[ProxyObservabilityField, object], RedactedProxyLogValue] = (
    render_proxy_observability_value
)

# Matches a signed artifact-content URL (absolute or path-relative) anywhere in a
# string and captures everything up to — but excluding — its query, so re.sub can
# drop the capability params (expiry/kid/sig) while leaving surrounding text and
# non-artifact URLs untouched. Query runs to the next whitespace/quote/angle bracket, and
# leaves the backslashes of an escaped quote, so that JSON around the URL still parses.
# Anchored on the literal path segment: an optional leading `scheme://host` group
# re-scanned and backtracked the alphanumeric run at every start position, which is
# quadratic in run length on strings that never match, and `re.sub` re-emitted that
# prefix verbatim anyway.
_ARTIFACT_CONTENT_URL_QUERY_RE = re.compile(r"(/v1/artifacts/[^/\s\"'<>]+/content/?)\?(?:[^\s\"'<>\\]|\\++(?![\"']))*+")

# Bearer JWTs occasionally leak into log messages via WebSocket connection URLs that
# pass `?token=Bearer%20<jwt>` as a query string. The token class spans base64url,
# standard base64 (`+ / =`) and opaque values (`~`), so a credential is consumed whole.
_BEARER_TOKEN_RE = re.compile(r"(?i)(token=)(?:Bearer(?:%20|\s+))?[A-Za-z0-9._%~+/=-]+")
# Streaming auth no longer honors `?apikey=<key>`, but a stale client can still put a live key in a URL.
_APIKEY_QUERY_RE = re.compile(r"(?i)(\bapikey=)[A-Za-z0-9._%~+/=-]+")
# Streaming credentials carried as `Sec-WebSocket-Protocol` items: `bearer.<jwt>` / `apikey.<key>`.
_WS_PROTOCOL_CREDENTIAL_RE = re.compile(r"(?i)\b(bearer|apikey)\.[A-Za-z0-9._~+/=-]+")
# `Authorization: Bearer <token>` / `Proxy-Authorization: Bearer <token>` header
# values (including dict-repr forms like `'authorization': 'Bearer ...'`). The whole
# credential after the scheme is dropped regardless of its shape: in a credential
# header there is no prose to protect, so all-alpha and short tokens are redacted too.
_AUTH_HEADER_BEARER_RE = re.compile(
    r"(?i)((?:proxy-)?authorization[\"']?\s*[:=]\s*[\"']?)Bearer(?:%20|\s+)[A-Za-z0-9._~+/=%-]+"
)
# Bare `Bearer <token>` inside exception strings / free text with no header context.
# Requires at least one non-alpha char and an 8-char minimum so prose like
# "Bearer authentication required" is preserved; header shapes are handled above.
_BEARER_CREDENTIAL_RE = re.compile(
    r"(?i)\bBearer(?:%20|\s+)(?=[A-Za-z0-9._~+/=%-]*[0-9._~+/=%-])[A-Za-z0-9._~+/=%-]{8,}"
)

# Placeholder emitted when a container is revisited during the walk. Breaks cycles
# and de-duplicates shared sub-graphs so the walk stays O(nodes) rather than
# fanning out exponentially under the depth cap.
_CIRCULAR = "<circular>"


def is_sensitive_key(key: typing.Any, *, redact_metadata: bool = False) -> bool:
    # Reached with arbitrary structlog kwargs and parsed JSON, so a key is not
    # guaranteed to be a string; a non-str key can never match an exact name.
    if not isinstance(key, str):
        return False
    normalized = key.lower()
    return normalized in SENSITIVE_FIELDS or (redact_metadata and normalized == "metadata")


def is_proxy_observability_key(key: object) -> bool:
    return _proxy_observability_field(key) is not None


def _proxy_observability_field(key: object) -> ProxyObservabilityField | None:
    if not isinstance(key, str):
        return None
    normalized = key.lower()
    exact = _PROXY_OBSERVABILITY_FIELDS.get(normalized)
    if exact is not None:
        return exact
    return next((field for suffix, field in _PROXY_OBSERVABILITY_SUFFIXES if normalized.endswith(suffix)), None)


def register_proxy_observability_renderer(
    renderer: typing.Callable[[ProxyObservabilityField, object], RedactedProxyLogValue],
) -> None:
    global _proxy_observability_renderer
    _proxy_observability_renderer = renderer


def redact_proxy_observability_value(key: object, value: object) -> RedactedProxyLogValue:
    if isinstance(value, RedactedProxyLogValue):
        return value
    field = _proxy_observability_field(key)
    if field is None:
        return RedactedProxyLogValue(REDACTED)
    try:
        rendered = _proxy_observability_renderer(field, value)
    except Exception:  # noqa: BLE001 - any renderer failure must fail closed at this boundary
        return RedactedProxyLogValue(REDACTED)
    if not isinstance(rendered, RedactedProxyLogValue):
        return RedactedProxyLogValue(REDACTED)
    return rendered


def strip_artifact_url_query(value: str) -> str:
    return _ARTIFACT_CONTENT_URL_QUERY_RE.sub(r"\1", value)


_MAX_LOGGED_QUERY_NAMES = 20
# A second pass must read "[query:k1,k2]" as one part of the URL, so these stay encoded in a name.
_ENCODED_IN_QUERY_NAME_RE = re.compile(r"[\s\"'<>#&=]")
_STRIPPED_QUERY_RE = re.compile(r"\[query:[^\s\"'<>#&=]*\]")
# A query can also begin with "&" and have no "?".
_QUERY_WITHOUT_MARK_RE = re.compile(r"\A([^?#]*?)&(?=[^\s\"'<>?&=]*=)")


def is_url_log_key(key: object) -> bool:
    if not isinstance(key, str):
        return False
    normalized = key.lower()
    if normalized not in ("url", "urls", "href") and not normalized.endswith(("_url", "_urls")):
        return False
    return not (is_sensitive_key(normalized) or is_proxy_observability_key(normalized))


def strip_url_query(value: str) -> str:
    """Drop URL userinfo and fragment, and replace the query with its key names: ``?[query:k1,k2]``."""
    if "?" not in value and "#" not in value and "@" not in value and not _QUERY_WITHOUT_MARK_RE.match(value):
        return value
    try:
        parts = urlsplit(value)
        without_userinfo = parts._replace(netloc=parts.netloc.rpartition("@")[2]).geturl()
        parts = urlsplit(_QUERY_WITHOUT_MARK_RE.sub(r"\1?", without_userinfo))
    except ValueError:
        return REDACTED
    netloc = parts.netloc.rpartition("@")[2]
    query = ""
    if _STRIPPED_QUERY_RE.fullmatch(parts.query):
        query = parts.query
    elif parts.query:
        names: dict[str, None] = {}
        for item in parts.query.split("&"):
            name, has_value, _raw = item.partition("=")
            if not has_value:
                continue
            names[_ENCODED_IN_QUERY_NAME_RE.sub(lambda match: quote(match[0]), unquote_plus(name))] = None
            if len(names) >= _MAX_LOGGED_QUERY_NAMES:
                break
        query = f"[query:{','.join(names)}]" if names else "[query]"
    stripped = urlunsplit((parts.scheme, netloc, parts.path, "", ""))
    return f"{stripped}?{query}" if query else stripped


# A quote ends a URL unless more of the same URL follows it.
_URL_REST = r"[^\s\"'<>]*(?:[\"'](?!https?://)(?=[\w%+&=/.-])[^\s\"'<>]*)*+"
_URL_IN_TEXT_RE = re.compile(rf"https?://{_URL_REST}", re.IGNORECASE)


def strip_url_queries_in_text(value: str) -> str:
    if "?" not in value and "#" not in value and "@" not in value:
        return value
    return _URL_IN_TEXT_RE.sub(lambda match: strip_url_query(match.group(0)), value)


# Masking runs first, so a URL can begin with a placeholder that covers everything up to or past its question mark.
_QUERY_AFTER_MASK_RE = re.compile(r"(\[(?:REDACTED_SECRET|redacted)\])[?#]?(?=[^\s\"'<>?&=/#]{1,100}=)")
_PRINTED_URL_OR_QUERY_RE = re.compile(rf"https?://{_URL_REST}|[?&]([^\s\"'<>?&=]*={_URL_REST})", re.IGNORECASE)
# JSON may write a slash as "\/", with more backslashes when it stands in another JSON text.
_ESCAPED_URL_RE = re.compile(rf"https?:(\\+)/\1/{_URL_REST}", re.IGNORECASE)


def _strip_printed_url_or_query(match: re.Match[str]) -> str:
    if match[1] is None:
        return strip_url_query(match[0])
    return match[0][0] + strip_url_query(f"?{match[1]}")[1:]


def _strip_escaped_url(match: re.Match[str]) -> str:
    return strip_url_query(match[0].replace(f"{match[1]}/", "/"))


def strip_url_queries_in_printed_object(value: str) -> str:
    value = _PRINTED_URL_OR_QUERY_RE.sub(_strip_printed_url_or_query, _QUERY_AFTER_MASK_RE.sub(r"\1?", value))
    return _ESCAPED_URL_RE.sub(_strip_escaped_url, value)


def llm_response_log_metadata(response: typing.Any) -> dict[str, str | int]:
    """Return content-free metadata suitable for logging an LLM response."""
    metadata: dict[str, str | int] = {"response_type": type(response).__name__}
    if isinstance(response, dict):
        metadata["response_keys_count"] = len(response)
    elif isinstance(response, (list, str)):
        metadata["response_length"] = len(response)
    return metadata


def redact_bearer_tokens_in_text(value: str) -> str:
    """Redact Bearer credentials from a single string.

    Covers `?token=Bearer%20<jwt>` and `?apikey=<key>` query strings, `bearer.<jwt>` / `apikey.<key>`
    WebSocket subprotocol items, `Authorization: Bearer <token>`
    (and `Proxy-Authorization`) header values of any token shape, and bare
    `Bearer <token>` runs in exception / free text (guarded against prose).
    """
    lowered = value.lower()
    if "token=" in lowered:
        value = _BEARER_TOKEN_RE.sub(r"\1<redacted>", value)
    if "apikey=" in lowered:
        value = _APIKEY_QUERY_RE.sub(r"\1<redacted>", value)
    if "bearer." in lowered or "apikey." in lowered:
        value = _WS_PROTOCOL_CREDENTIAL_RE.sub(r"\1.<redacted>", value)
    if "authorization" in lowered:
        value = _AUTH_HEADER_BEARER_RE.sub(r"\1Bearer <redacted>", value)
    if "bearer" in lowered:
        value = _BEARER_CREDENTIAL_RE.sub("Bearer <redacted>", value)
    return value


def _redact_string(value: str) -> str:
    return redact_bearer_tokens_in_text(strip_artifact_url_query(value))


def redact_sensitive_fields(
    obj: typing.Any,
    _depth: int = 0,
    *,
    redact_metadata: bool = False,
    _seen: dict[int, typing.Any] | None = None,
) -> typing.Any:
    """Redact sensitive fields, semantic proxy fields, bearer credentials, and artifact-URL capability queries.

    Field names use exact-match (case-insensitive) rather than substring/regex
    to avoid false positives on fields like ``credential_id``, ``author``, or
    ``page_token`` which contain sensitive substrings but are not secrets. Bearer
    credentials embedded in nested string values are stripped too, so a header dict
    like ``{"Proxy-Authorization": "Bearer sk-..."}`` cannot slip through under a
    key name the middleware does not classify.
    Semantic proxy fields are rendered by the registered observability renderer.
    """
    if isinstance(obj, str):
        sanitized_value = _redact_string(obj)
        if sanitized_value.lstrip()[:1] not in {"{", "["}:
            return sanitized_value
        if _depth > 20:
            return REDACTED
        has_repeated_field = False

        def keep_last(pairs: list[tuple[str, typing.Any]]) -> dict[str, typing.Any]:
            nonlocal has_repeated_field
            fields = dict(pairs)
            has_repeated_field = has_repeated_field or len(fields) != len(pairs)
            return fields

        try:
            parsed_value = json.loads(sanitized_value, object_pairs_hook=keep_last)
        except json.JSONDecodeError:
            return sanitized_value
        except (ValueError, RecursionError):
            # JSON with an integer past the interpreter's digit limit, or nested too deep to read.
            return REDACTED
        redacted_value = redact_sensitive_fields(parsed_value, _depth + 1, redact_metadata=redact_metadata, _seen=_seen)
        # Only the last of repeated fields is parsed, so the text can hold more than was looked at.
        if has_repeated_field or redacted_value != parsed_value:
            return json.dumps(redacted_value)
        return sanitized_value

    # Bound total node count, not just depth: a shared or cyclic container fans out
    # exponentially under the depth cap on this synchronous per-record walk.
    if isinstance(obj, (BaseModel, Mapping, list, tuple, set, frozenset)):
        if _seen is None:
            _seen = {}
        marker = id(obj)
        if marker in _seen:
            return _CIRCULAR
        # Holds obj itself, because the id of a freed temporary (parsed JSON, a model's dump) goes to the next one.
        _seen[marker] = obj

    if _depth > 20:
        if isinstance(obj, (BaseModel, Mapping, list, tuple, set, frozenset)):
            return REDACTED
        return obj
    if isinstance(obj, BaseModel):
        # A model kwarg is otherwise rendered in full by the log formatter, carrying
        # whatever sensitive fields it declares. model_dump bypasses the model's own
        # __repr__ OTP masking, so re-apply the action-payload redaction (masks
        # input_text `text`/`totp_*` in OTP context) before the generic field pass.
        try:
            dumped = obj.model_dump()
        except Exception:
            return REDACTED
        dumped = redact_action_payload_for_log(dumped)
        return redact_sensitive_fields(dumped, _depth + 1, redact_metadata=redact_metadata, _seen=_seen)
    if isinstance(obj, Mapping):
        return {
            k: (
                REDACTED
                if is_sensitive_key(k, redact_metadata=redact_metadata)
                else redact_proxy_observability_value(k, v)
                if is_proxy_observability_key(k)
                else redact_sensitive_fields(v, _depth + 1, redact_metadata=redact_metadata, _seen=_seen)
            )
            for k, v in obj.items()
        }
    if isinstance(obj, list):
        return [redact_sensitive_fields(item, _depth + 1, redact_metadata=redact_metadata, _seen=_seen) for item in obj]
    if isinstance(obj, tuple):
        return tuple(
            redact_sensitive_fields(item, _depth + 1, redact_metadata=redact_metadata, _seen=_seen) for item in obj
        )
    if isinstance(obj, (set, frozenset)):
        try:
            return type(obj)(
                redact_sensitive_fields(item, _depth + 1, redact_metadata=redact_metadata, _seen=_seen) for item in obj
            )
        except TypeError:
            # Redaction maps hashables to hashables except a frozen model, which
            # dumps to an unhashable dict.
            return obj
    return obj
