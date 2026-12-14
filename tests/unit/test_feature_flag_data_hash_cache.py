import asyncio

import pytest

from skyvern.forge.sdk.experimentation.providers import (
    BaseExperimentationProvider,
    DataHashFreshnessCache,
)


class FakeClock:
    def __init__(self) -> None:
        self.current_time = 0.0

    def now(self) -> float:
        return self.current_time

    def advance(self, seconds: float) -> None:
        self.current_time += seconds


class SequenceExperimentationProvider(BaseExperimentationProvider):
    def __init__(self, enabled_results: list[bool]) -> None:
        super().__init__()
        self.enabled_results = enabled_results
        self.enabled_calls = 0
        self.prepare_calls: list[tuple[str, bool]] = []

    async def _prepare_feature_flag_resolution(self, feature_name: str, *, cached: bool) -> None:
        self.prepare_calls.append((feature_name, cached))

    async def _is_feature_enabled(self, feature_name: str, distinct_id: str, properties: dict | None = None) -> bool:
        self.enabled_calls += 1
        return self.enabled_results.pop(0)

    async def _get_value(self, feature_name: str, distinct_id: str, properties: dict | None = None) -> str | None:
        return None

    async def _get_payload(self, feature_name: str, distinct_id: str, properties: dict | None = None) -> str | None:
        return None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method", ["is_feature_enabled_cached", "resolve_feature_flag_cached", "resolve_feature_flag_strict"]
)
async def test_cached_boolean_resolutions_reuse_rate_limit_results(method: str) -> None:
    provider = SequenceExperimentationProvider([False, True])
    resolve = getattr(provider, method)

    assert await resolve("RATE_LIMITING_ENABLED", "test-user", {"tier": "standard"}) is False
    assert await resolve("RATE_LIMITING_ENABLED", "test-user", {"tier": "standard"}) is False
    assert await resolve("RATE_LIMITING_ENABLED", "test-user", {"tier": "premium"}) is True


@pytest.mark.asyncio
async def test_data_hash_freshness_cache_single_flights_concurrent_cold_misses() -> None:
    cache = DataHashFreshnessCache(ttl_seconds=30)
    refresh_count = 0
    refresh_started = asyncio.Event()
    release_refresh = asyncio.Event()

    async def refresh() -> None:
        nonlocal refresh_count
        refresh_count += 1
        refresh_started.set()
        await release_refresh.wait()

    tasks = [asyncio.create_task(cache.refresh_if_stale(refresh)) for _ in range(10)]
    await refresh_started.wait()
    await asyncio.sleep(0)

    assert refresh_count == 1

    release_refresh.set()
    await asyncio.gather(*tasks)

    assert refresh_count == 1


@pytest.mark.asyncio
async def test_data_hash_freshness_cache_serves_stale_value_during_in_flight_refresh() -> None:
    clock = FakeClock()
    cache = DataHashFreshnessCache(ttl_seconds=30, clock=clock.now)
    local_value = "old"
    refresh_started = asyncio.Event()
    release_refresh = asyncio.Event()

    async def initial_refresh() -> None:
        pass

    await cache.refresh_if_stale(initial_refresh)
    clock.advance(31)

    async def refresh() -> None:
        nonlocal local_value
        refresh_started.set()
        await release_refresh.wait()
        local_value = "new"

    async def read_value() -> str:
        await cache.refresh_if_stale(refresh)
        return local_value

    first_read = asyncio.create_task(read_value())
    await refresh_started.wait()

    assert await asyncio.wait_for(read_value(), timeout=0.05) == "old"

    release_refresh.set()
    assert await first_read == "new"
