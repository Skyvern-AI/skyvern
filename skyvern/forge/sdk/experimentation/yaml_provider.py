import json
from os import fstat, stat_result
from pathlib import Path
from stat import S_ISREG
from threading import RLock
from time import monotonic
from typing import TYPE_CHECKING, Annotated, Any, Literal

import structlog
import yaml
from pydantic import BaseModel, ConfigDict, Field, JsonValue, StringConstraints, model_validator
from yaml.nodes import MappingNode, ScalarNode

from skyvern.forge.sdk.experimentation.providers import BaseExperimentationProvider
from skyvern.utils.yaml_loader import NoDatesSafeLoader

if TYPE_CHECKING:
    from posthog import Posthog

LOG = structlog.get_logger()
_RELOAD_INTERVAL_SECONDS = 5.0
_FileFingerprint = tuple[int, int, int, int, int]
NonBlankString = Annotated[str, StringConstraints(pattern=r"\S")]
Percentage = Annotated[int, Field(ge=0, le=100)]


class _UniqueKeysLoader(NoDatesSafeLoader):
    def construct_mapping(self, node: MappingNode, deep: bool = False) -> dict[Any, Any]:
        seen: set[str] = set()
        for key_node, _ in node.value:
            line = key_node.start_mark.line + 1
            if not isinstance(key_node, ScalarNode) or key_node.tag != "tag:yaml.org,2002:str":
                raise ValueError(f"Expected a string mapping key at line {line}")
            if key_node.value in seen:
                raise ValueError(f"Duplicate mapping key at line {line}")
            seen.add(key_node.value)
        return super().construct_mapping(node, deep=deep)


class _YamlModel(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)


class _Predicate(_YamlModel):
    property: NonBlankString
    operator: Literal["exact", "is_not", "icontains", "not_icontains"]
    value: NonBlankString | Annotated[list[NonBlankString], Field(min_length=1)]

    @model_validator(mode="after")
    def validate_operator_value(self) -> "_Predicate":
        if self.operator in {"icontains", "not_icontains"} and not isinstance(self.value, str):
            raise ValueError(f"{self.operator} requires a string value")
        return self


class _Rule(_YamlModel):
    when: list[_Predicate]
    value: bool | NonBlankString
    rollout_percentage: Percentage | None = None

    @model_validator(mode="after")
    def validate_targeting(self) -> "_Rule":
        if not self.when and self.rollout_percentage is None:
            raise ValueError("A rule must have predicates or a rollout_percentage")
        return self


class _Flag(_YamlModel):
    default: bool | NonBlankString = False
    rules: list[_Rule] = Field(default_factory=list)
    payloads: dict[str, JsonValue] = Field(default_factory=dict)
    variant_weights: Annotated[dict[NonBlankString, Percentage], Field(min_length=1)] | None = None

    def variant_names(self) -> set[str]:
        values = [self.default, *(rule.value for rule in self.rules)]
        return {value for value in values if isinstance(value, str)}

    @model_validator(mode="after")
    def validate_values(self) -> "_Flag":
        if any(rule.value is False for rule in self.rules):
            raise ValueError("A conditional value cannot be false")
        variants = self.variant_names()
        if self.variant_weights is not None:
            if sum(self.variant_weights.values()) != 100:
                raise ValueError("Variant weights must total 100")
            if isinstance(self.default, str):
                raise ValueError("Use default: true for unconditional weighted assignment")
            if variants - self.variant_weights.keys():
                raise ValueError("Overrides must name a weighted variant")
            variants = set(self.variant_weights)
        elif variants and (self.default is True or any(rule.value is True for rule in self.rules)):
            raise ValueError("A flag cannot combine boolean enablement with variants")
        if variants.intersection({"false", "False"}):
            raise ValueError("Variant names cannot use the reserved false payload key")
        payload_keys = (variants or {"true"}) | {"false"}
        if self.payloads.keys() - payload_keys:
            raise ValueError("Payload keys must be boolean results or declared variants")
        return self


class _FlagFile(_YamlModel):
    flags: dict[NonBlankString, _Flag]


def _compile_group(value: bool | str, predicates: list[_Predicate], percentage: int | None = None) -> dict[str, Any]:
    group: dict[str, Any] = {
        "properties": [
            {"key": predicate.property, "type": "person", "operator": predicate.operator, "value": predicate.value}
            for predicate in predicates
        ]
    }
    if isinstance(value, str):
        group["variant"] = value
    if percentage is not None:
        group["rollout_percentage"] = percentage
    return group


def _compile_flag(key: str, flag: _Flag) -> dict[str, Any]:
    groups = [_compile_group(rule.value, rule.when, rule.rollout_percentage) for rule in flag.rules]
    if flag.default is not False:
        groups.append(_compile_group(flag.default, []))
    weights = flag.variant_weights or dict.fromkeys(sorted(flag.variant_names()), 0)
    return {
        "key": key,
        "active": True,
        "filters": {
            "groups": groups,
            "multivariate": {
                "variants": [{"key": variant, "rollout_percentage": weight} for variant, weight in weights.items()]
            },
            "payloads": {
                ("False" if result == "false" else result): json.dumps(payload, allow_nan=False)
                for result, payload in flag.payloads.items()
            },
        },
    }


def _fingerprint(info: stat_result) -> _FileFingerprint:
    if not S_ISREG(info.st_mode):
        raise OSError("Feature flags require a regular file")
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _read_file(path: Path, expected: _FileFingerprint) -> bytes:
    with path.open("rb") as source:
        if _fingerprint(fstat(source.fileno())) != expected:
            raise OSError("Feature flag file changed before reading")
        content = source.read()
        if _fingerprint(fstat(source.fileno())) != expected or _fingerprint(path.stat()) != expected:
            raise OSError("Feature flag file changed while reading")
    return content


def _load_client(content: bytes) -> "Posthog":
    # The SDK is in the server extra, while the embedded app can use the no-op provider.
    from posthog import Posthog  # noqa: PLC0415

    try:
        loader = _UniqueKeysLoader(content.decode("utf-8"))
        try:
            data = loader.get_single_data()
        finally:
            loader.dispose()
    except yaml.MarkedYAMLError as exc:
        mark = exc.problem_mark
        location = f" at line {mark.line + 1}, column {mark.column + 1}" if mark else ""
        raise ValueError(f"Invalid feature flag YAML{location}") from None
    except Exception:
        # Malformed explicitly tagged scalars can raise built-in exceptions in PyYAML.
        raise ValueError("Invalid feature flag YAML or unsupported flag schema") from None

    try:
        flag_file = _FlagFile.model_validate(data)
        flags = [_compile_flag(key, flag) for key, flag in flag_file.flags.items()]
    except (ValueError, RecursionError):
        raise ValueError("Invalid feature flag YAML or unsupported flag schema") from None
    client = Posthog(api_key="local", send=False, sync_mode=True)
    client.feature_flags = flags
    client.group_type_mapping = {}
    client.cohorts = {}
    return client


class YamlExperimentationProvider(BaseExperimentationProvider):
    def __init__(self, path: Path) -> None:
        super().__init__()
        self._path = path
        # Local SDK evaluation never suspends. Share this lock with cache lookups and writes
        # so a synchronous refresh on another thread cannot leave a stale cached result.
        self._resolution_cache_guard = RLock()
        try:
            fingerprint = _fingerprint(path.stat())
            content = _read_file(path, fingerprint)
        except OSError:
            raise ValueError("Could not load feature flags from the configured YAML file") from None
        self._client = _load_client(content)
        self._loaded_file = self._checked_file = fingerprint
        self._next_check = monotonic() + _RELOAD_INTERVAL_SECONDS
        self._reload_failed = False

    def _refresh_if_due(self) -> None:
        # Callers hold the same guard used for cache lookup and mutation.
        now = monotonic()
        if now < self._next_check:
            return
        self._next_check = now + _RELOAD_INTERVAL_SECONDS
        try:
            fingerprint = _fingerprint(self._path.stat())
            if fingerprint == self._checked_file:
                if fingerprint == self._loaded_file:
                    self._reload_failed = False
                return
            content = _read_file(self._path, fingerprint)
            self._checked_file = fingerprint
            client = _load_client(content)
        except (OSError, ValueError):
            if not self._reload_failed:
                LOG.warning("Could not reload local feature flags; keeping the previous snapshot")
                self._reload_failed = True
            return
        self._client = client
        self._loaded_file = fingerprint
        self._reload_failed = False
        self.invalidate_resolution_caches()

    async def _prepare_feature_flag_resolution(self, feature_name: str, *, cached: bool) -> None:
        with self._resolution_cache_guard:
            self._refresh_if_due()

    def is_configured_for(self, feature_name: str) -> bool:
        with self._resolution_cache_guard:
            self._refresh_if_due()
            return feature_name in self._client.feature_flags_by_key

    def is_feature_enabled_in_memory(self, feature_name: str, distinct_id: str, properties: dict | None = None) -> bool:
        with self._resolution_cache_guard:
            self._refresh_if_due()
            try:
                return bool(
                    self._client.feature_enabled(
                        feature_name,
                        distinct_id,
                        person_properties=properties or {},
                        only_evaluate_locally=True,
                        send_feature_flag_events=False,
                    )
                )
            except Exception:
                LOG.warning("Failed to resolve YAML feature flag in memory")
                return False

    async def _resolve_feature_flag_strict(
        self, feature_name: str, distinct_id: str, properties: dict | None = None
    ) -> bool | None:
        return self._client.feature_enabled(
            feature_name,
            distinct_id,
            person_properties=properties or {},
            only_evaluate_locally=True,
            send_feature_flag_events=False,
        )

    async def _resolve_feature_flag(
        self, feature_name: str, distinct_id: str, properties: dict | None = None
    ) -> bool | None:
        try:
            return await self._resolve_feature_flag_strict(feature_name, distinct_id, properties)
        except Exception:
            LOG.warning("Failed to resolve YAML feature flag", feature_name=feature_name)
            return None

    async def _is_feature_enabled(self, feature_name: str, distinct_id: str, properties: dict | None = None) -> bool:
        return bool(await self._resolve_feature_flag(feature_name, distinct_id, properties))

    async def _get_value(self, feature_name: str, distinct_id: str, properties: dict | None = None) -> str | None:
        try:
            value = self._client.get_feature_flag(
                feature_name,
                distinct_id,
                person_properties=properties or {},
                only_evaluate_locally=True,
                send_feature_flag_events=False,
            )
            return value if isinstance(value, str) else None
        except Exception:
            LOG.warning("Failed to resolve YAML feature flag value", feature_name=feature_name)
            return None

    async def _get_payload(self, feature_name: str, distinct_id: str, properties: dict | None = None) -> str | None:
        try:
            return self._client.get_feature_flag_payload(
                feature_name,
                distinct_id,
                person_properties=properties or {},
                only_evaluate_locally=True,
                send_feature_flag_events=False,
            )
        except Exception:
            LOG.warning("Failed to resolve YAML feature flag payload", feature_name=feature_name)
            return None
