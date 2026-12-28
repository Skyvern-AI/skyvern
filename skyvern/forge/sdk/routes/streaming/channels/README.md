# Channels

A "channel", as used within the streaming mechanism of our remote browsers,
is a WebSocket fit to some particular purpose.

Every live view is a CDP screencast. A viewer opens up to three sockets, and each one stands alone:

| Socket | Route module | Carries |
|--------|--------------|---------|
| Screencast | `screenshot.py` (`/stream/browser_sessions/{id}`, task and workflow-run variants) | JPEG frames from `Page.startScreencast`, as JSON |
| CDP input | `cdp_input.py` (`/stream/cdp_input/...`) | Mouse and keyboard input, and take-control, replayed over CDP |
| Messages | `messages.py` + `channels/message.py` (`/stream/messages/...`) | JSON commands: clipboard copy and paste, navigate, reload, history, screenshots, clearing browser data |

The message channel runs its commands through an `ExecutionChannel` (`channels/execution.py`), a short-lived
Playwright handle on the session's browser that `channels/cdp.py` connects over CDP.

The CDP input socket and the message channel both move the page through `page_moves.py`. It checks an address before the
move, and again where the page lands.

No socket depends on another, so the sockets of one viewer may reach different API servers and need no sticky
sessions. `ChannelKey` (organization, the workflow run or browser session, and `client_id`) still keys the
CDP input registry, so one viewer's input socket replaces its own earlier one.

## Lifecycle

The message channel verifies its backing entity on connect (`verify.py`) and runs two loops under `collect()`,
which fails fast: a verification loop that re-reads the entity every 5 seconds, and the socket's own I/O loop.
When either loop ends, the other is cancelled and the channel closes its socket and clears its state.

## Where the browser comes from

`PERSISTENT_SESSIONS_MANAGER.get_observer_browser_state` gives the screencast and the message channel a browser
handle. When this process launched the browser (`BROWSER_STREAMING_MODE=cdp`) the handle is in-process;
otherwise it is a `connect_over_cdp` to the session's routed `browser_address`.
