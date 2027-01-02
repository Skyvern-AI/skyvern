"""Model-input evidence: local tool-surface dumps and the opt-in accepted-call record."""

from __future__ import annotations

import contextvars
import dataclasses
import hashlib
import json
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from json.encoder import encode_basestring_ascii
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse
from uuid import uuid4

import structlog
from agents.agent_output import AgentOutputSchemaBase
from agents.handoffs import Handoff
from agents.items import TResponseInputItem, TResponseOutputItem
from agents.model_settings import ModelSettings
from agents.tool import Tool
from agents.usage import Usage
from openai.types.responses import ResponseUsage
from pydantic import BaseModel, JsonValue
from pydantic_core import to_jsonable_python

from skyvern.forge import app

TOOL_SURFACE_VERSION = "copilot-model-tool-surface-v1"
MODEL_CALL_RECORD_VERSION = "model-call-record-v1"
MODEL_CALL_FIDELITY = "prepared-sdk-contract; not provider wire bytes"
LOG = structlog.get_logger()

FinishValue = int | str | bool | dict[str, str] | None


@dataclass(frozen=True, slots=True)
class SerializedToolSurface:
    payload: dict[str, Any]
    sha256: str


@dataclass(frozen=True, slots=True)
class _PendingModelInputCapture:
    path: Path
    payload: dict[str, Any]
    redaction_parameters: dict[str, Any]


_PENDING_MODEL_INPUT_CAPTURE: contextvars.ContextVar[_PendingModelInputCapture | None] = contextvars.ContextVar(
    "_PENDING_MODEL_INPUT_CAPTURE",
    default=None,
)


def serialize_tool_surface(tools: list[Any]) -> SerializedToolSurface:
    """Serialize the ordered FunctionTool contract passed to the model."""

    payload = {
        "version": TOOL_SURFACE_VERSION,
        "tools": [
            {
                "name": tool.name,
                "description": tool.description or "",
                "params_json_schema": tool.params_json_schema,
                "strict_json_schema": tool.strict_json_schema,
            }
            for tool in tools
        ],
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode()
    return SerializedToolSurface(payload=payload, sha256=hashlib.sha256(encoded).hexdigest())


def register_pending_model_input_capture(
    *,
    path: Path,
    payload: dict[str, Any],
    redaction_parameters: dict[str, Any],
) -> None:
    """Bind an input dump to the next model request in this async context."""

    _PENDING_MODEL_INPUT_CAPTURE.set(
        _PendingModelInputCapture(
            path=path,
            payload=payload,
            redaction_parameters=redaction_parameters,
        )
    )


def clear_pending_model_input_capture() -> None:
    _PENDING_MODEL_INPUT_CAPTURE.set(None)


def attach_tool_surface_to_pending_capture(tools: list[Any]) -> None:
    """Finish a pending dump with the exact surface about to reach the model."""

    pending = _PENDING_MODEL_INPUT_CAPTURE.get()
    _PENDING_MODEL_INPUT_CAPTURE.set(None)
    if pending is None:
        return

    try:
        surface = serialize_tool_surface(tools)
        payload = {
            **pending.payload,
            "tool_surface": surface.payload,
            "tool_surface_sha256": surface.sha256,
        }
        parameters = pending.redaction_parameters
        if parameters:
            payload = app.AGENT_FUNCTION.redact_codeblock_parameter_values(payload, parameters)
        if not isinstance(payload, dict):
            payload = {}
        serialized = json.dumps(payload, indent=2, default=str)
        if parameters:
            serialized = app.AGENT_FUNCTION.redact_codeblock_parameter_values(serialized, parameters)
        pending.path.write_text(serialized if isinstance(serialized, str) else "")
    except Exception:  # noqa: BLE001 - optional capture evidence must never block the model call
        LOG.warning("Failed to attach tool surface to Ember model-input capture")


_SETTINGS_FIELDS = frozenset(
    {
        "temperature",
        "top_p",
        "frequency_penalty",
        "presence_penalty",
        "tool_choice",
        "parallel_tool_calls",
        "truncation",
        "max_tokens",
        "reasoning",
        "verbosity",
        "store",
        "prompt_cache_retention",
        "include_usage",
        "response_include",
        "top_logprobs",
        "prompt_cache_options",
    }
)
_REPLAY_SAFE_EXTRA_ARGS = frozenset(
    {
        "reasoning_effort",
        "allowed_openai_params",
        "timeout",
        "api_version",
        "service_tier",
        "thinking",
        "vertex_location",
        "cache_control_injection_points",
        "model_info",
    }
)
# A replayer supplies its own credentials and decides fallbacks by route, so naming these does not disqualify replay.
_RESUPPLIED_EXTRA_ARGS = frozenset({"api_key", "vertex_credentials", "fallbacks"})
_RESPONSES_HOP_FIELDS = frozenset(
    {
        "model",
        "input",
        "tools",
        "text",
        "tool_choice",
        "reasoning",
        "temperature",
        "top_p",
        "max_output_tokens",
        "parallel_tool_calls",
        "prompt_cache_key",
        "store",
        "stream",
        "num_retries",
        "max_retries",
        *_REPLAY_SAFE_EXTRA_ARGS,
    }
)
_RESPONSES_EXTRA_BODY_FIELDS = frozenset({"prompt_cache_options"})
_IMAGE_PART_TYPES = frozenset({"input_image", "image_url"})
WITHHELD_IMAGE_URL = "[withheld image url]"
_SIZING_CHUNK_CHARS = 1 << 13


@dataclass(frozen=True, slots=True)
class ModelCallAttempt:
    attempt_id: str
    hop_index: int
    model: str
    error_type: str | None = None
    # Hop 0 holds the full allowlisted envelope; a later hop holds only the keys whose values differ from hop 0.
    envelope_json: str | None = None


@dataclass(frozen=True, slots=True)
class ModelCallRecord:
    version: str
    fidelity: str
    call_id: str
    model_call_index: int
    route: Literal["chat", "responses"]
    stream: bool
    model: str
    attempts: tuple[ModelCallAttempt, ...]
    accepted_attempt_id: str | None
    request_json: str | None
    response_json: str | None
    request_bytes: int
    response_bytes: int
    oversize: bool
    exact_replay: bool
    missing: tuple[str, ...]
    # The names in missing that rule out exact replay; exact_replay is False exactly when this is non-empty.
    replay_blockers: tuple[str, ...]
    unscrubbed_images: int
    finish: dict[str, FinishValue]


@dataclass(frozen=True, slots=True)
class ModelCallObserver:
    """Caller-owned sink for accepted model calls; the sink is called synchronously and must not block."""

    sink: Callable[[ModelCallRecord], None]
    max_record_bytes: int
    redaction_parameters: Callable[[], dict[str, Any]] | None = None


def _dumped_string_bytes(text: str, budget: int) -> int:
    # json.dumps escapes quotes, control and non-ASCII characters, so a string can dump at several times its length.
    total = 2
    for start in range(0, len(text), _SIZING_CHUNK_CHARS):
        total += len(encode_basestring_ascii(text[start : start + _SIZING_CHUNK_CHARS])) - 2
        if total > budget:
            break
    return total


def _estimate_json_bytes(value: object, limit: int) -> int:
    # Walks references and sizes strings a chunk at a time, so an oversized payload is rejected before it is copied.
    total = 0
    stack = [value]
    while stack and total <= limit:
        item = stack.pop()
        if isinstance(item, str):
            total += _dumped_string_bytes(item, limit - total)
        elif isinstance(item, (bytes, bytearray)):
            total += len(item) * 4 // 3 + 2
        elif isinstance(item, dict):
            total += 2 + 4 * len(item)
            stack.extend(item.keys())
            stack.extend(item.values())
        elif isinstance(item, (list, tuple)):
            total += 2 + len(item)
            stack.extend(item)
        elif isinstance(item, BaseModel):
            stack.append(item.__dict__)
        else:
            total += 8
    return total


def _recorded_base_url(base_url: str | None) -> tuple[str | None, bool]:
    if base_url is None:
        return None, True
    parsed = urlparse(base_url)
    if "@" not in parsed.netloc and not (parsed.query or parsed.fragment or parsed.params):
        return base_url, True
    port = f":{parsed.port}" if parsed.port else ""
    return f"{parsed.scheme}://{parsed.hostname or ''}{port}{parsed.path}", False


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def _output_schema_contract(output_schema: AgentOutputSchemaBase | None) -> dict[str, JsonValue] | None:
    if output_schema is None:
        return None
    plain = output_schema.is_plain_text()
    return {
        "name": output_schema.name(),
        "is_plain_text": plain,
        "json_schema": None if plain else output_schema.json_schema(),
        "strict_json_schema": output_schema.is_strict_json_schema(),
    }


@dataclass(slots=True)
class PendingModelCall:
    observer: ModelCallObserver
    call_id: str = field(default_factory=lambda: f"mc_{uuid4().hex}")
    route: Literal["chat", "responses"] = "chat"
    model: str = ""
    stream: bool = False
    base_url: str | None = None
    request_json: str | None = None
    request_bytes: int = 0
    attempts: list[ModelCallAttempt] = field(default_factory=list)
    # Each omitted name maps to whether it rules out exact replay.
    missing: dict[str, bool] = field(default_factory=dict)
    oversize: bool = False
    unscrubbed_images: int = 0
    retained_bytes: int = 0
    # Digests of hop 0's unrecorded keys, so a later hop can name a changed credential or endpoint without holding it.
    hop0_digests: dict[str, str] = field(default_factory=dict)

    def _omit(self, name: str, *, disqualifies: bool = True) -> None:
        self.missing[name] = disqualifies or self.missing.get(name, False)

    def _capture_failed(self, exc: Exception) -> None:
        self._omit("capture_error")
        LOG.warning("Model call capture failed", error_type=type(exc).__name__)

    def _settings_contract(self, model_settings: ModelSettings) -> dict[str, object]:
        settings: dict[str, object] = {}
        for settings_field in dataclasses.fields(model_settings):
            value = getattr(model_settings, settings_field.name)
            if settings_field.name in _SETTINGS_FIELDS:
                settings[settings_field.name] = value
            elif settings_field.name == "extra_args" and value:
                kept = {key: arg for key, arg in value.items() if key in _REPLAY_SAFE_EXTRA_ARGS}
                for key in value:
                    if key not in kept:
                        self._omit(f"model_settings.extra_args.{key}", disqualifies=key not in _RESUPPLIED_EXTRA_ARGS)
                settings["extra_args"] = kept or None
            elif value:
                self._omit(f"model_settings.{settings_field.name}")
        return settings

    def _withhold_image_urls(self, root: JsonValue, path: str, *, count: bool) -> int:
        nodes = 0
        stack: list[tuple[JsonValue, str]] = [(root, path)]
        while stack:
            item, item_path = stack.pop()
            nodes += 1
            if isinstance(item, dict):
                nodes += len(item)
                if item.get("type") in _IMAGE_PART_TYPES:
                    self._withhold_image_url(item, item_path, count=count)
                stack.extend((value, f"{item_path}/{key}") for key, value in item.items())
            elif isinstance(item, list):
                stack.extend((value, f"{item_path}/{index}") for index, value in enumerate(item))
        return nodes

    def _withhold_image_url(self, part: dict[str, JsonValue], path: str, *, count: bool) -> None:
        image = part.get("image_url")
        holder = image if isinstance(image, dict) else part
        key = "url" if isinstance(image, dict) else "image_url"
        url = holder.get(key)
        if isinstance(url, str) and url.startswith(("http://", "https://")):
            holder[key] = WITHHELD_IMAGE_URL
            if count:
                self._omit(f"image_bytes:{path}")
        elif isinstance(url, str) and url.startswith("data:") and count:
            self.unscrubbed_images += 1
        if isinstance(part.get("file_id"), str) and count:
            self._omit(f"image_reference:{path}", disqualifies=False)

    def _encode(
        self, value: dict[str, object], path: str, *, count_images: bool = True, budget: int | None = None
    ) -> JsonValue | None:
        if self.oversize:
            return None
        if budget is None:
            budget = self.observer.max_record_bytes - self.retained_bytes
        estimate = _estimate_json_bytes(value, budget)
        if estimate > budget:
            self._mark_oversize()
            return None
        jsonable: JsonValue = to_jsonable_python(value, fallback=str)
        nodes = self._withhold_image_urls(jsonable, path, count=count_images)
        parameters = self.observer.redaction_parameters() if self.observer.redaction_parameters else None
        if not parameters:
            self._omit("redaction_not_requested", disqualifies=False)
            return jsonable
        if not app.AGENT_FUNCTION.can_redact_codeblock_parameter_values():
            self._omit("redaction_unavailable")
            return None
        # The node cap only bounds the scrubber's work, so it gets headroom over this module's own count.
        redacted = app.AGENT_FUNCTION.redact_codeblock_parameter_values(
            jsonable,
            parameters,
            max_disclosure_chars=self.observer.max_record_bytes,
            max_disclosure_nodes=nodes * 2,
        )
        if not isinstance(redacted, (dict, list)):
            self._omit("redaction_overflow")
            return None
        if redacted != jsonable:
            self._omit("redacted_values")
        return redacted

    def _dump(self, jsonable: JsonValue) -> str | None:
        text = json.dumps(jsonable, separators=(",", ":"))
        if self.retained_bytes + len(text) > self.observer.max_record_bytes:
            self._mark_oversize()
            return None
        self.retained_bytes += len(text)
        return text

    def _mark_oversize(self) -> None:
        self.oversize = True
        self._omit("oversize")

    def snapshot_request(
        self,
        *,
        route: Literal["chat", "responses"],
        model: str,
        base_url: str | None,
        api_key_set: bool,
        system_instructions: str | None,
        input: str | list[TResponseInputItem],
        model_settings: ModelSettings,
        tools: list[Tool],
        output_schema: AgentOutputSchemaBase | None,
        handoffs: Sequence[Handoff],
        stream: bool,
        provider_retries_disabled: bool,
    ) -> None:
        self.route = route
        self.model = model
        self.stream = stream
        try:
            self.base_url, complete_base_url = _recorded_base_url(base_url)
            if not complete_base_url:
                self._omit("base_url")
            request: dict[str, object] = {
                "model": model,
                "base_url": self.base_url,
                "model_settings": self._settings_contract(model_settings),
                "output_schema": _output_schema_contract(output_schema),
                "handoffs": [
                    {
                        "tool_name": handoff.tool_name,
                        "tool_description": handoff.tool_description,
                        "input_json_schema": handoff.input_json_schema,
                        "strict_json_schema": handoff.strict_json_schema,
                    }
                    for handoff in handoffs
                ],
                "stream": stream,
                "provider_retries_disabled": provider_retries_disabled,
            }
            if api_key_set:
                self._omit("api_key", disqualifies=False)
            # The Responses route records its instructions, input and tools once, in hop 0's envelope as dispatched.
            if route == "chat":
                request["system_instructions"] = system_instructions
                request["input"] = input
                request["tools"] = serialize_tool_surface(tools).payload
                self._omit("provider_messages", disqualifies=False)
                # LiteLLM reports the primary model even when a fallback answered, so any fallback may have served.
                if (model_settings.extra_args or {}).get("fallbacks"):
                    self._omit("fallback_request")
                self.attempts.append(ModelCallAttempt(attempt_id=f"{self.call_id}:0", hop_index=0, model=model))
            encoded = self._encode(request, "request")
            if encoded is not None:
                self.request_json = self._dump(encoded)
            self.request_bytes = (
                len(self.request_json) if self.request_json is not None else _estimate_json_bytes(request, sys.maxsize)
            )
        except Exception as exc:
            self._capture_failed(exc)

    def snapshot_hop(self, hop_index: int, hop_kwargs: dict[str, object]) -> None:
        attempt = ModelCallAttempt(
            attempt_id=f"{self.call_id}:{hop_index}", hop_index=hop_index, model=str(hop_kwargs.get("model"))
        )
        self.attempts.append(attempt)
        try:
            envelope: dict[str, object] = {}
            for key, value in hop_kwargs.items():
                if key in _RESPONSES_HOP_FIELDS:
                    envelope[key] = value
                elif key == "extra_body" and isinstance(value, dict):
                    kept = {name: item for name, item in value.items() if name in _RESPONSES_EXTRA_BODY_FIELDS}
                    for name in value:
                        if name not in kept:
                            self._omit(f"extra_body.{name}")
                    if kept:
                        envelope["extra_body"] = kept
                else:
                    self._name_unrecorded_hop_key(hop_index, key, value)
            # Only a later hop's differences from hop 0 are retained, so its transient copy gets the whole ceiling.
            budget = None if hop_index == 0 else self.observer.max_record_bytes
            encoded = self._encode(envelope, f"attempts/{hop_index}", count_images=hop_index == 0, budget=budget)
            envelope_json: str | None = None
            if isinstance(encoded, dict):
                if hop_index > 0:
                    first = self.attempts[0].envelope_json
                    hop0: dict[str, JsonValue] = json.loads(first) if first is not None else {}
                    encoded = {key: value for key, value in encoded.items() if key not in hop0 or hop0[key] != value}
                envelope_json = self._dump(encoded)
                self.attempts[-1] = dataclasses.replace(attempt, envelope_json=envelope_json)
            if hop_index == 0:
                self.request_bytes += (
                    len(envelope_json) if envelope_json is not None else _estimate_json_bytes(envelope, sys.maxsize)
                )
        except Exception as exc:
            self._capture_failed(exc)

    def _name_unrecorded_hop_key(self, hop_index: int, key: str, value: object) -> None:
        digest = _digest(value)
        if hop_index == 0:
            self.hop0_digests[key] = digest
            # snapshot_request already names the call's own key and records its base URL.
            withheld = key != "api_key" and not (key == "api_base" and value == self.base_url)
        else:
            withheld = self.hop0_digests.get(key) != digest
        if withheld and value is not None:
            self._omit(f"attempts/{hop_index}.{key}", disqualifies=False)

    def hop_failed(self, error_type: str) -> None:
        if self.attempts:
            self.attempts[-1] = dataclasses.replace(self.attempts[-1], error_type=error_type)

    def emit(
        self,
        *,
        output: list[TResponseOutputItem],
        usage: Usage | ResponseUsage | None,
        response_id: str | None,
        model_call_index: int,
        finish: dict[str, FinishValue],
    ) -> None:
        response_json: str | None = None
        try:
            if self.route == "responses" and self.attempts and self.attempts[-1].hop_index > 0:
                self._omit("fallback_served")
            encoded = self._encode({"output": output, "usage": usage, "response_id": response_id}, "response")
            if encoded is not None:
                response_json = self._dump(encoded)
        except Exception as exc:
            self._capture_failed(exc)
        attempts = tuple(self.attempts)
        request_json = self.request_json
        if self.oversize:
            response_json = request_json = None
            attempts = tuple(dataclasses.replace(attempt, envelope_json=None) for attempt in attempts)
        if request_json is None:
            self._omit("request_json")
        replay_blockers = tuple(name for name, blocks_replay in self.missing.items() if blocks_replay)
        record = ModelCallRecord(
            version=MODEL_CALL_RECORD_VERSION,
            fidelity=MODEL_CALL_FIDELITY,
            call_id=self.call_id,
            model_call_index=model_call_index,
            route=self.route,
            stream=self.stream,
            model=self.model,
            attempts=attempts,
            accepted_attempt_id=attempts[-1].attempt_id if attempts else None,
            request_json=request_json,
            response_json=response_json,
            request_bytes=self.request_bytes,
            response_bytes=len(response_json) if response_json is not None else 0,
            oversize=self.oversize,
            exact_replay=not replay_blockers,
            missing=tuple(self.missing),
            replay_blockers=replay_blockers,
            unscrubbed_images=self.unscrubbed_images,
            finish=finish,
        )
        try:
            self.observer.sink(record)
        except Exception as exc:
            LOG.warning("Model call observer failed", error_type=type(exc).__name__)
