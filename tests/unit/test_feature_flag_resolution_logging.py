from typing import Any

import pytest

from skyvern.forge.sdk.core import skyvern_context
from skyvern.forge.sdk.core.skyvern_context import SkyvernContext
from skyvern.forge.sdk.experimentation import providers as providers_module
from skyvern.forge.sdk.experimentation.providers import BaseExperimentationProvider


class CaptureLogger:
    def __init__(self) -> None:
        self.records: list[tuple[str, str, dict[str, Any]]] = []

    def debug(self, event: str, **kwargs: Any) -> None:
        self.records.append(("debug", event, kwargs))

    def info(self, event: str, **kwargs: Any) -> None:
        self.records.append(("info", event, kwargs))

    def warning(self, event: str, **kwargs: Any) -> None:
        self.records.append(("warning", event, kwargs))

    def exception(self, event: str, **kwargs: Any) -> None:
        self.records.append(("exception", event, kwargs))


class FakeExperimentationProvider(BaseExperimentationProvider):
    def __init__(
        self,
        *,
        enabled_results: list[bool] | None = None,
        value_results: list[str | None] | None = None,
        payload_results: list[Any] | None = None,
    ) -> None:
        super().__init__()
        self.enabled_results = list(enabled_results or [])
        self.value_results = list(value_results or [])
        self.payload_results = list(payload_results or [])
        self.enabled_calls: list[tuple[str, str, dict | None]] = []
        self.value_calls: list[tuple[str, str, dict | None]] = []
        self.payload_calls: list[tuple[str, str, dict | None]] = []

    async def _is_feature_enabled(self, feature_name: str, distinct_id: str, properties: dict | None = None) -> bool:
        self.enabled_calls.append((feature_name, distinct_id, properties))
        resolved_value = self.enabled_results.pop(0)
        return resolved_value

    async def _get_value(self, feature_name: str, distinct_id: str, properties: dict | None = None) -> str | None:
        self.value_calls.append((feature_name, distinct_id, properties))
        resolved_value = self.value_results.pop(0)
        return resolved_value

    async def _get_payload(self, feature_name: str, distinct_id: str, properties: dict | None = None) -> Any:
        self.payload_calls.append((feature_name, distinct_id, properties))
        resolved_value = self.payload_results.pop(0)
        return resolved_value


@pytest.fixture(autouse=True)
def reset_context() -> None:
    skyvern_context.reset()
    yield
    skyvern_context.reset()


def _set_logger(monkeypatch: pytest.MonkeyPatch, logger: CaptureLogger) -> None:
    monkeypatch.setattr(skyvern_context, "LOG", logger)
    monkeypatch.setattr(providers_module, "LOG", logger)


def test_workflow_feature_flags_uses_last_effective_value_for_feature(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    logger = CaptureLogger()
    _set_logger(monkeypatch, logger)
    skyvern_context.set(
        SkyvernContext(
            organization_id="org_123",
            workflow_run_id="wr_123",
            workflow_permanent_id="wfp_123",
        )
    )

    providers_module.record_feature_flag_resolution(
        feature_name="YESCAPTCHA_VERSION",
        resolution_kind="value",
        resolved_value=None,
    )
    providers_module.record_feature_flag_resolution(
        feature_name="YESCAPTCHA_VERSION",
        resolution_kind="value",
        resolved_value="1-3-0",
    )

    skyvern_context.reset()

    summary_fields = [fields for _, event, fields in logger.records if event == "workflow_feature_flags"][0]
    assert summary_fields["feature_resolutions"]["YESCAPTCHA_VERSION"] == "1-3-0"


@pytest.mark.asyncio
async def test_get_value_cached_caches_none_and_uses_sorted_properties_key() -> None:
    provider = FakeExperimentationProvider(value_results=[None, "variant-b"])
    properties_a = {"workflow_permanent_id": "wfp_123", "organization_id": "org_123"}
    properties_b = {"organization_id": "org_123", "workflow_permanent_id": "wfp_123"}
    properties_c = {"organization_id": "org_123", "workflow_permanent_id": "wfp_123", "task_url": "https://example.com"}

    assert await provider.get_value_cached("VALUE_FLAG", "distinct_123", properties_a) is None
    assert await provider.get_value_cached("VALUE_FLAG", "distinct_123", properties_b) is None
    assert await provider.get_value_cached("VALUE_FLAG", "distinct_123", properties_c) == "variant-b"

    assert provider.value_calls == [
        ("VALUE_FLAG", "distinct_123", properties_a),
        ("VALUE_FLAG", "distinct_123", properties_c),
    ]


@pytest.mark.asyncio
async def test_get_payload_cached_caches_none_payload_results() -> None:
    provider = FakeExperimentationProvider(payload_results=[None, {"mode": "burst"}])
    properties = {"organization_id": "org_123"}
    other_properties = {"organization_id": "org_123", "task_url": "https://example.com"}

    assert await provider.get_payload_cached("PAYLOAD_FLAG", "distinct_123", properties) is None
    assert await provider.get_payload_cached("PAYLOAD_FLAG", "distinct_123", properties) is None
    assert await provider.get_payload_cached("PAYLOAD_FLAG", "distinct_123", other_properties) == {"mode": "burst"}

    assert provider.payload_calls == [
        ("PAYLOAD_FLAG", "distinct_123", properties),
        ("PAYLOAD_FLAG", "distinct_123", other_properties),
    ]


@pytest.mark.asyncio
async def test_cached_helpers_use_independent_caches_per_resolution_kind() -> None:
    provider = FakeExperimentationProvider(
        enabled_results=[True],
        value_results=["variant-a"],
        payload_results=[{"mode": "burst"}],
    )
    properties = {"organization_id": "org_123"}

    assert await provider.is_feature_enabled_cached("SHARED_FLAG", "distinct_123", properties) is True
    assert await provider.is_feature_enabled_cached("SHARED_FLAG", "distinct_123", properties) is True
    assert await provider.get_value_cached("SHARED_FLAG", "distinct_123", properties) == "variant-a"
    assert await provider.get_value_cached("SHARED_FLAG", "distinct_123", properties) == "variant-a"
    assert await provider.get_payload_cached("SHARED_FLAG", "distinct_123", properties) == {"mode": "burst"}
    assert await provider.get_payload_cached("SHARED_FLAG", "distinct_123", properties) == {"mode": "burst"}

    assert provider.enabled_calls == [("SHARED_FLAG", "distinct_123", properties)]
    assert provider.value_calls == [("SHARED_FLAG", "distinct_123", properties)]
    assert provider.payload_calls == [("SHARED_FLAG", "distinct_123", properties)]
