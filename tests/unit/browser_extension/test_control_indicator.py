from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

EXTENSION = Path(__file__).parents[3] / "skyvern/browser_extension/extension"


def run_node(script: str) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required for indicator contract coverage")
    script = script.replace("EXTENSION_URI", json.dumps(EXTENSION.as_uri() + "/"))
    result = subprocess.run(
        [node, "--input-type=module", "--eval", script],
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_indicator_visibility_requires_scope_and_connection_and_binds_query_to_sender() -> None:
    """Disconnects and revocations must hide the indicator; queries cannot read another tab."""
    run_node("""
import assert from 'node:assert/strict';
const { IndicatorState } = await import(EXTENSION_URI + 'indicator_state.js');
const deliveries = [];
const indicator = new IndicatorState({ sendMessage: (id, state) => deliveries.push({ id, ...state }) });
const query = id => indicator.query({ tab: { id }, frameId: 0 });
indicator.onScopeChange(7, true);
assert.equal(query(7).visible, false);
indicator.setConnected(true);
assert.equal(deliveries.at(-1).visible, true);
const connected = query(7);
assert.equal(connected.visible, true);
assert.equal(query(8).visible, false);
assert.equal(indicator.query({ tabId: 7, frameId: 0 }), null);
assert.equal(indicator.query({ tab: { id: 7 }, frameId: 1 }), null);
indicator.onScopeChange(7, false);
assert.equal(query(7).visible, false);
assert.equal(deliveries.at(-1).visible, false);
indicator.onScopeChange(7, true);
indicator.setConnected(false);
assert.equal(query(7).visible, false);
assert.equal(deliveries.at(-1).visible, false);
assert.ok(query(7).revision > connected.revision);
indicator.setConnected(true);
assert.equal(query(7).visible, true);
""")


ROUTER_SETUP = """
import assert from 'node:assert/strict';
const { DebuggerRouter } = await import(EXTENSION_URI + 'debugger_router.js');
const events = [];
let detachListener;
let chromeCommand = async () => ({ data: 'pixels' });
let message = async () => ({ ok: true });
let shown = true;
const lease = { assertCurrent() {}, invalidated: new Promise(() => {}) };
globalThis.chrome = { debugger: {
  onEvent: { addListener() {} },
  onDetach: { addListener(fn) { detachListener = fn; } },
  sendCommand(target, method, params) {
    events.push({ type: 'capture', method });
    return chromeCommand(target, method, params);
  },
} };
const router = new DebuggerRouter({
  tabScope: {
    async runTabOperation(tabId, operation, generation, allow, classify) {
      classify?.(lease);
      return operation(lease);
    },
    async assertControllableLocked() {},
    async handleDebuggerDetachLocked() {},
  },
  sendEvent() {}, onAttachedChange() {},
  isIndicatorVisible: () => shown,
  sendIndicatorMessage(tabId, payload) {
    events.push({ tabId, ...payload });
    return message(payload);
  },
  commandTimeoutMs: 20,
});
router.attachedTabs.add(7);
router.attachStates.set(7, { status: 'attached' });
const send = (method = 'Page.captureScreenshot', extra = {}) => router.send({ tabId: 7, method, ...extra });
const tick = () => new Promise(resolve => setTimeout(resolve, 0));
"""


def test_capture_suppression_order_and_best_effort_timeout() -> None:
    """Capture must wait for hide acknowledgment, but a missing script must not block it."""
    run_node(
        ROUTER_SETUP
        + """
let acknowledge;
message = () => new Promise(resolve => { acknowledge = resolve; });
const first = send();
await tick();
assert.equal(events.length, 1);
assert.equal(events[0].type, 'skyvern.indicator.suppress');
acknowledge({ ok: true });
assert.deepEqual(await first, { result: { data: 'pixels' } });
assert.deepEqual(events.map(x => x.type), ['skyvern.indicator.suppress', 'capture', 'skyvern.indicator.release']);
assert.equal(events[0].token, events[2].token);
message = async () => ({ ok: true });
events.length = 0;
await send('Page.startScreencast');
assert.deepEqual(events.map(x => x.type), ['capture']);
events.length = 0;
shown = false;
await send();
assert.deepEqual(events.map(x => x.type), ['capture']);
shown = true;
events.length = 0;
message = () => new Promise(() => {});
await send();
assert.deepEqual(events.map(x => x.type), ['skyvern.indicator.suppress', 'capture', 'skyvern.indicator.release']);
for (const fail of [() => { throw new Error('no script'); }, async () => { throw new Error('no tab'); }]) {
  message = fail;
  assert.deepEqual(await send(), { result: { data: 'pixels' } });
}
console.log('PASS capture waits for suppression acknowledgment and tolerates an unavailable content script');
"""
    )


@pytest.mark.parametrize("terminal", ["resolve", "reject", "detach", "lease", "dispatch_failure"])
def test_capture_release_tracks_underlying_command_settlement(terminal: str) -> None:
    """Timeout/cancellation must keep pending pixels hidden; settlement or detach must release them."""
    run_node(
        ROUTER_SETUP
        + """
const { ProtocolError, ERROR_CODES } = await import(EXTENSION_URI + 'protocol.js');
const terminal = TERMINAL;
const cancellation = new ProtocolError(ERROR_CODES.COMMAND_TIMEOUT, 'lease invalidated');
if (terminal === 'lease') router.commandTimeoutMs = 1000;
let resolveCommand, rejectCommand, cancelLease;
lease.invalidated = new Promise((_, reject) => { cancelLease = reject; });
chromeCommand = () => {
  if (terminal === 'dispatch_failure') throw new Error('Chrome refused the command');
  return new Promise((resolve, reject) => { resolveCommand = resolve; rejectCommand = reject; });
};
// Child-session timeouts leave Chrome running; lease cancellation must do the same.
const pending = send('Page.captureScreenshot', { sessionId: 'child' }).catch(error => error);
if (terminal === 'lease') {
  await tick();
  cancelLease(cancellation);
}
const outcome = await pending;
if (terminal === 'lease') assert.equal(outcome, cancellation);
else assert.equal(outcome.code, terminal === 'dispatch_failure' ? 'CDP_ERROR' : 'COMMAND_TIMEOUT');
if (terminal !== 'dispatch_failure') {
  assert.deepEqual(events.map(x => x.type), ['skyvern.indicator.suppress', 'capture']);
  if (terminal === 'detach') {
    router.tabScope.runTabOperation = () => new Promise(() => {});
    detachListener({ tabId: 7 }, 'canceled_by_user');
    await tick();
    assert.equal(events.at(-1).type, 'skyvern.indicator.release');
    resolveCommand({});
  } else if (terminal === 'reject') {
    rejectCommand(new Error('capture failed'));
  } else {
    resolveCommand({ data: 'late pixels' });
  }
}
await tick();
assert.deepEqual(events.map(x => x.type), ['skyvern.indicator.suppress', 'capture', 'skyvern.indicator.release']);
assert.equal(events[0].token, events[2].token);
assert.equal(router.captureReleases.size, 0);
console.log('PASS suppression survives wrapper cancellation and ends on settlement or detach');
""".replace("TERMINAL", json.dumps(terminal))
    )
