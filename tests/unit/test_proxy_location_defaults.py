import pytest

from skyvern.config import settings
from skyvern.schemas.proxy_location import GeoTarget, ProxyLocation, ProxyLocationInput, runtime_proxy_location

GEO_TARGET = GeoTarget(country="GB", city="London")
CUSTOM_PROXY = {"url": "http://proxy.example.com:8080"}


@pytest.mark.parametrize("default_none_enabled", [False, True])
@pytest.mark.parametrize("selected", [None, ProxyLocation.RESIDENTIAL, ProxyLocation.NONE, GEO_TARGET, CUSTOM_PROXY])
def test_only_a_missing_proxy_location_takes_the_rollout_default(
    monkeypatch: pytest.MonkeyPatch, selected: ProxyLocationInput, default_none_enabled: bool
) -> None:
    """Catches a default that ignores its rollout setting or replaces the exit a user chose."""
    monkeypatch.setattr(settings, "RUNTIME_PROXY_DEFAULT_NONE_ENABLED", default_none_enabled)
    default = ProxyLocation.NONE if default_none_enabled else ProxyLocation.RESIDENTIAL

    assert runtime_proxy_location(selected) is (default if selected is None else selected)
