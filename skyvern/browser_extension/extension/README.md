# Install Skyvern Agent for development

The **Skyvern Agent** extension is plain JavaScript and does not require a build step. The recommended setup is:

```bash
skyvern browser extension-install
```

This prints the unpacked extension directory and best-effort opens `chrome://extensions`.

To set it up manually:

1. Print the unpacked extension directory:

   ```bash
   skyvern browser extension-path
   ```

2. Open `chrome://extensions`, enable **Developer mode**, and click **Load unpacked**.
3. Select the directory printed by the command.
4. Start the local MCP server in extension mode:

   ```bash
   skyvern run mcp --browser-extension
   ```

5. Start explicit pairing:

   ```bash
   skyvern browser extension-pair
   ```

6. The pairing page hands off automatically; click **Approve pairing** in the **Skyvern Agent** confirmation tab
   (the single approval step).

The local pairing page checks that the extension is available before it claims the single-use offer. If pairing starts
before the extension is loaded, keep the page open. It retains the offer and continues automatically after the
extension becomes available.

7. Add controllable tabs to the **Skyvern Controlled** group.

Skyvern moves a popup into its opener's window and adds it to the opener's **Skyvern Controlled** group.
The new tab becomes active only if the opener was active.
If Chrome rejects the move, Skyvern keeps control of the separate popup.
If Skyvern moves the popup but cannot add it to the group, it stays open in the opener's window as a normal tab.

Every controlled HTTP(S) tab shows a glowing frame and the label "Skyvern is controlling this tab" while the agent is connected.
To stop control of a tab, select **Remove from Skyvern Controlled** in the extension popup.
You can also drag the tab out of the group.
Tabs open before an extension update show the frame after their next reload or navigation.
A fullscreen video or element covers the frame.

Direct JavaScript evaluation is unavailable in extension mode. The `dom.evaluate` operation returns `OP_NOT_ALLOWED`:

> Direct JavaScript evaluation is unavailable in extension mode. Use skyvern_observe, skyvern_get_html, skyvern_find, or skyvern_get_value to inspect the page. Use skyvern_click or skyvern_type to interact.

This restriction also applies to `skyvern_evaluate` and tools that call it.
Use the inspection and interaction tools. Do not reroute the expression through CDP or another injection API.
Fixed value fills with `skyvern_type(input_method="value")` remain available. A debugger disconnect is a separate connection problem.

On POSIX, extension mode uses the persistent broker by default. The first broker start automatically validates or
initializes its journal and copies an existing legacy credential into the owner-only broker run directory, or creates
matching owner-only legacy and broker credentials. `skyvern browser extension-broker-enable` is still available as an
explicit idempotent enable/start command, but normal setup does not require it.

The broker keeps the extension-facing port reserved after an MCP process exits, and multiple MCP agents share one
daemon concurrently. A successful pairing creates one persisted workstation approval shared by all MCP agents. Revoke
it with `skyvern browser extension-revoke-workstation`; add `--all` to clear live interactive approvals as the full
kill switch. Interactive approval is bound to a continuously connected agent: it survives overlap socket replacement
(needed for MV3 and network reconnects) but dies on a true disconnect. Each approved agent leases its own tabs, popups
follow their opener, and user-shared tabs go to the first agent that claims them. A disconnected extension gets a
short reconnect window before session creation opens the one-click pairing page for you. Use
`skyvern browser extension-broker-status` to inspect sanitized state and `skyvern browser extension-broker-stop` to
drain the daemon and release the configured port.

The extension owns only tabs it creates for an explicit `tabs.create` request. It records ownership in Chrome session storage.
A successful reset closes those tabs while the extension still owns them. When you unshare a tab or debugger recovery fails,
the extension gives up ownership and leaves the tab open. A later reset leaves it open too.

Skyvern controls a tab or popup that Chrome opens from a controlled tab only while the new tab is in scope.
On release or successful reset, the extension leaves the tab open and tries to remove it from the group.
If Skyvern cannot add the tab to scope, it leaves the tab open and tries to remove it from the opener's group.
If the tab was already shared, a failed second attempt leaves it shared.
The client can still close a tab in scope with `tabs.remove`.

When another extension loads its own frame inside a controlled tab, Chrome can end the debugger session with
`target_closed`. The bridge attempts recovery only while connected and authenticated, with no release pending.
The tab must still be open, scoped, not discarded or quarantined, and on a permitted HTTP(S) URL.
User cancellation, restricted URLs, closed tabs, and failed recovery keep the hand-back behavior above.

Recovery emits `debugger.detached`, removes foreign extension frames, attaches again, then emits `scope.tabAdded`
for the same Chrome tab. It checks the tab and its controlled group again before announcing success.
The adapter closes the old Playwright page and announces a fresh page. Failure emits `scope.tabRemoved` and ungroups the tab.
Commands and fixed DOM operations return `DEBUGGER_DETACHED` during recovery.
Only a client `debugger.attach` received after the new announcement lifts this command fence.
An attach request queued before the announcement cannot lift it.

While the indicator reports agent control, the script removes foreign frames on insertion or a frame's `src` change.
After removing a frame, it removes the outermost empty shadow host before the first ancestor with content; reinserted hosts are checked again.
Whitespace, metadata, empty containers, and foreign frames do not count as content; checks stop after 200 elements and preserve the host.
The first insertion still cuts the debugger session off once because Chrome starts navigation before the script can remove the frame.
Observation stops when agent control ends; it covers at most 200 document and shadow roots in total, pruning detached roots when full.

Each tab allows eight recovery starts in any ten seconds, across page changes.
Each recovery allows three attach attempts within three seconds, with a two-second timeout per attach.
Only errors naming a foreign extension URL get another attempt, after 100 ms.
Before each attempt, a packaged script removes the foreign frames and checks their shadow hosts for content.
The worker waits up to 300 ms for removal; its request expires after 500 ms.
Missing scripts, timeouts, and invalid replies count as zero removals. Reload a tab opened before an extension update to install the script.
The script visits at most 5,000 elements and five levels of same-origin child documents, including closed shadow roots.

A step interrupted by the cut-off fails once. After successful recovery, the next step can use the fresh page.
Scripts holding the old `Page`, frame, or element references must obtain new ones.
Page routes and other page-scoped state do not carry over. Recovery does not retry the interrupted action.
Context init scripts can run again in the unchanged document.
Existing limits for nested frames inside an out-of-process frame still apply.

The script cannot reach cross-origin child documents or identify foreign frames with a concealed destination URL.
Other extensions' in-page frames and their hosts disappear; their toolbar pop-ups remain available.
It does not undo other page changes, such as elements made `inert` by another extension.
An extension that keeps creating new frames can exhaust the recovery budget.
Chrome can show its debugger information bar again after attachment.

To opt into the legacy embedded relay on POSIX, set exactly:

```bash
SKYVERN_BROWSER_EXTENSION_BROKER=0
```

Unset, `1`, and every other value use the broker. The opt-out may be placed in the same environment or env-file chain
used by the Skyvern CLI. Windows currently uses the legacy path automatically and logs broker code
`UNSUPPORTED_PLATFORM`; no opt-out setting is required.

The extension connects outbound to `ws://127.0.0.1:19777/extension/v1` by default. To use another port, set
`SKYVERN_BROWSER_EXTENSION_PORT` for the MCP process and enter the same port under **Advanced settings** in the popup.

In broker mode, `extension.secret` is daemon-owned and `skyvern browser extension-token` intentionally refuses to copy
it. Use the explicit pairing command instead. The popup token-paste flow remains available only with the legacy opt-out.

Debugger-backed tools display Chrome's debugger infobar. Clicking **Cancel** in
the infobar revokes debugger access. Removing a tab with the popup or dragging it out of **Skyvern Controlled** revokes
all extension access to that tab.

For the complete setup, security model, and limitations, see
[Browsers: use your own Chrome](https://www.skyvern.com/docs/browsers#share-tabs-with-a-local-mcp-server).
