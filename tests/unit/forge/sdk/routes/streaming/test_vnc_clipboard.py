from __future__ import annotations

import pytest

from skyvern.forge.sdk.routes.streaming.channels.vnc import (
    KeyState,
    MessageType,
    VncChannel,
)


def make_vnc_channel() -> VncChannel:
    channel = object.__new__(VncChannel)
    channel.remote_clipboard_synced_at = None
    return channel


def test_client_cut_text_message_type_matches_rfb_protocol() -> None:
    assert MessageType.ClientCutText.value == 6


def rfb_key(keysym: int, down: bool) -> bytes:
    return bytes([4, int(down), 0, 0]) + keysym.to_bytes(4, "big")


# Current frontends send macOS Cmd as Super_L; older ones sent left Cmd as Alt_L.
@pytest.mark.parametrize("cmd_keysym", [0xFFEB, 0xFFE9])
def test_cmd_v_is_paste_for_either_cmd_keysym(cmd_keysym: int) -> None:
    channel = make_vnc_channel()
    channel.key_state = KeyState()
    v_down = rfb_key(ord("v"), True)

    channel.update_key_state(rfb_key(cmd_keysym, True))
    assert channel.key_state.is_paste(v_down) is True

    channel.update_key_state(rfb_key(cmd_keysym, False))
    assert channel.key_state.is_paste(v_down) is False
