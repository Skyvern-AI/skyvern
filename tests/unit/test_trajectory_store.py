from collections.abc import Iterator

import pytest

from skyvern.cli.core import trajectory_store


@pytest.fixture(autouse=True)
def reset_trajectory_store() -> Iterator[None]:
    trajectory_store._trajectories.clear()
    yield
    trajectory_store._trajectories.clear()


def test_append_and_get_trajectory() -> None:
    entry = {"tool_name": "click", "selector": "#submit"}

    trajectory_store.append_trajectory_entry(api_key_hash="hash-a", session_id="session-1", entry=entry)

    assert trajectory_store.get_trajectory(api_key_hash="hash-a", session_id="session-1") == ([entry], False, True)
    assert trajectory_store.get_trajectory(api_key_hash="hash-a", session_id="unknown") == ([], False, False)


def test_byte_overflow_drops_oldest(monkeypatch: pytest.MonkeyPatch) -> None:
    first = {"value": "first"}
    second = {"value": "second"}
    max_single_entry_bytes = max(
        trajectory_store._json_size([first]),
        trajectory_store._json_size([second]),
    )
    monkeypatch.setattr(trajectory_store, "MAX_BYTES", max_single_entry_bytes)

    trajectory_store.append_trajectory_entry(api_key_hash="hash-a", session_id="session-1", entry=first)
    trajectory_store.append_trajectory_entry(api_key_hash="hash-a", session_id="session-1", entry=second)

    assert trajectory_store.get_trajectory(api_key_hash="hash-a", session_id="session-1") == ([second], True, True)


def test_same_session_id_is_isolated_by_api_key_hash() -> None:
    trajectory_store.append_trajectory_entry(
        api_key_hash="hash-a",
        session_id="shared-session",
        entry={"owner": "a"},
    )

    assert trajectory_store.get_trajectory(api_key_hash="hash-b", session_id="shared-session") == ([], False, False)
    assert trajectory_store.get_trajectory(api_key_hash=None, session_id="shared-session") == ([], False, False)
    assert trajectory_store.get_trajectory(api_key_hash="hash-a", session_id="shared-session") == (
        [{"owner": "a"}],
        False,
        True,
    )


def test_per_tenant_cap_self_evicts_without_touching_other_tenants(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [100.0]
    monkeypatch.setattr(trajectory_store, "MAX_SESSIONS_PER_TENANT", 2)
    monkeypatch.setattr(trajectory_store.time, "monotonic", lambda: now[0])

    trajectory_store.append_trajectory_entry(api_key_hash="hash-b", session_id="other-tenant", entry={"value": 0})
    for index in range(3):
        now[0] += 1.0
        trajectory_store.append_trajectory_entry(
            api_key_hash="hash-a",
            session_id=f"session-{index}",
            entry={"value": index},
        )

    assert trajectory_store.get_trajectory(api_key_hash="hash-a", session_id="session-0") == ([], False, False)
    assert trajectory_store.get_trajectory(api_key_hash="hash-a", session_id="session-1") == (
        [{"value": 1}],
        False,
        True,
    )
    assert trajectory_store.get_trajectory(api_key_hash="hash-a", session_id="session-2") == (
        [{"value": 2}],
        False,
        True,
    )
    assert trajectory_store.get_trajectory(api_key_hash="hash-b", session_id="other-tenant") == (
        [{"value": 0}],
        False,
        True,
    )


def test_global_cap_evicts_least_recently_touched_session(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [100.0]
    monkeypatch.setattr(trajectory_store, "MAX_SESSIONS", 2)
    monkeypatch.setattr(trajectory_store.time, "monotonic", lambda: now[0])

    trajectory_store.append_trajectory_entry(api_key_hash="hash-a", session_id="session-1", entry={"value": 1})
    now[0] = 101.0
    trajectory_store.append_trajectory_entry(api_key_hash="hash-b", session_id="session-2", entry={"value": 2})
    now[0] = 102.0
    trajectory_store.get_trajectory(api_key_hash="hash-a", session_id="session-1")
    now[0] = 103.0
    trajectory_store.append_trajectory_entry(api_key_hash="hash-c", session_id="session-3", entry={"value": 3})

    assert trajectory_store.get_trajectory(api_key_hash="hash-b", session_id="session-2") == ([], False, False)
    assert trajectory_store.get_trajectory(api_key_hash="hash-a", session_id="session-1") == (
        [{"value": 1}],
        False,
        True,
    )
    assert trajectory_store.get_trajectory(api_key_hash="hash-c", session_id="session-3") == (
        [{"value": 3}],
        False,
        True,
    )
