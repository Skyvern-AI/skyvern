import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { useCdpInput } from "./useCdpInput";

const mocks = vi.hoisted(() => ({
  credentialGetter: vi.fn(async () => null),
  copyText: vi.fn(async () => true),
  getWebSocketProtocols: vi.fn(async () => ["skyvern.v1", "bearer.test-token"]),
}));

vi.mock("@/hooks/useCredentialGetter", () => ({
  useCredentialGetter: () => mocks.credentialGetter,
}));

vi.mock("@/util/env", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/util/env")>()),
  getWebSocketProtocols: mocks.getWebSocketProtocols,
}));

vi.mock("@/util/copyText", () => ({
  copyText: mocks.copyText,
}));

type SocketListener = (event: Event) => void;

class MockWebSocket {
  static readonly OPEN = 1;
  static instances: MockWebSocket[] = [];

  readonly readyState = MockWebSocket.OPEN;
  bufferedAmount = 0;
  readonly send = vi.fn();
  readonly close = vi.fn();

  private listeners: Record<string, SocketListener[]> = {};

  constructor() {
    MockWebSocket.instances.push(this);
  }

  addEventListener(type: string, listener: SocketListener) {
    this.listeners[type] = [...(this.listeners[type] ?? []), listener];
  }

  emitClose(code: number) {
    const event = new CloseEvent("close", { code });
    for (const listener of this.listeners.close ?? []) {
      listener(event);
    }
  }

  emitMessage(data: string) {
    const event = new MessageEvent("message", { data });
    for (const listener of this.listeners.message ?? []) {
      listener(event);
    }
  }
}

async function renderInputHook() {
  const { result } = renderHook(() =>
    useCdpInput({
      clientId: "client-test",
      inputWsUrl: "wss://input.test",
      interactive: true,
      pictureShown: true,
      viewportWidth: 1280,
      viewportHeight: 720,
    }),
  );

  await act(async () => {
    await Promise.resolve();
  });
  return result;
}

async function renderControllingInputHook(
  clipboardCallbacks: {
    onClipboardPaste?: (text: string) => void;
    onClipboardPasteError?: () => void;
    onClipboardCopy?: () => void;
    forwardCopyShortcut?: boolean;
    onToggleConsole?: () => void;
  } = {},
) {
  const { result } = renderHook(() =>
    useCdpInput({
      clientId: "client-test",
      inputWsUrl: "wss://input.test",
      interactive: true,
      pictureShown: true,
      viewportWidth: 1280,
      viewportHeight: 720,
      ...clipboardCallbacks,
    }),
  );

  await act(async () => {
    await Promise.resolve();
  });
  readyLatestSocket();
  act(() => {
    result.current.setUserIsControlling(true);
  });

  return result;
}

async function renderWheelInputHook() {
  const hook = renderHook(() =>
    useCdpInput({
      clientId: "client-test",
      inputWsUrl: "wss://input.test",
      interactive: true,
      pictureShown: true,
      viewportWidth: 1280,
      viewportHeight: 720,
    }),
  );

  await act(async () => {
    await Promise.resolve();
  });

  const container = document.createElement("div");
  const image = document.createElement("img");
  vi.spyOn(image, "getBoundingClientRect").mockReturnValue({
    x: 0,
    y: 0,
    top: 0,
    right: 1280,
    bottom: 720,
    left: 0,
    width: 1280,
    height: 720,
    toJSON: () => ({}),
  });
  container.appendChild(image);
  Object.defineProperty(hook.result.current.containerRef, "current", {
    configurable: true,
    value: container,
  });

  readyLatestSocket();
  act(() => {
    hook.result.current.setUserIsControlling(true);
  });
  latestSocketSend().mockClear();

  return { ...hook, container };
}

function fakeKeyboardEvent(
  key: string,
  code: string,
  modifiers: Partial<
    Pick<
      React.KeyboardEvent,
      "altKey" | "ctrlKey" | "metaKey" | "shiftKey" | "repeat"
    >
  > = {},
): React.KeyboardEvent {
  return {
    key,
    code,
    altKey: modifiers.altKey ?? false,
    ctrlKey: modifiers.ctrlKey ?? false,
    metaKey: modifiers.metaKey ?? false,
    shiftKey: modifiers.shiftKey ?? false,
    repeat: modifiers.repeat ?? false,
    preventDefault: vi.fn(),
    stopPropagation: vi.fn(),
  } as unknown as React.KeyboardEvent;
}

type FakeMouseEventOptions = {
  clientX?: number;
  clientY?: number;
  button?: number;
  buttons?: number;
  detail?: number;
};

function fakeMouseEvent(
  xOrOptions: number | FakeMouseEventOptions = {},
  y?: number,
): React.MouseEvent<HTMLImageElement> {
  const options =
    typeof xOrOptions === "number"
      ? { clientX: xOrOptions, clientY: y }
      : xOrOptions;
  return {
    button: options.button ?? 0,
    buttons: options.buttons ?? 0,
    detail: options.detail ?? 1,
    clientX: options.clientX ?? 640,
    clientY: options.clientY ?? 360,
    altKey: false,
    ctrlKey: false,
    metaKey: false,
    shiftKey: false,
    currentTarget: {
      getBoundingClientRect: () => ({
        left: 0,
        top: 0,
        width: 1280,
        height: 720,
      }),
    },
  } as unknown as React.MouseEvent<HTMLImageElement>;
}

function latestSocketSend() {
  const socket = MockWebSocket.instances[MockWebSocket.instances.length - 1];
  if (!socket) throw new Error("No WebSocket was constructed");
  return socket.send;
}

function readyLatestSocket() {
  const socket = MockWebSocket.instances[MockWebSocket.instances.length - 1]!;
  act(() => socket.emitMessage(JSON.stringify({ kind: "ready" })));
}

function closeLatestSocket(code: number) {
  const socket = MockWebSocket.instances[MockWebSocket.instances.length - 1];
  if (!socket) throw new Error("No WebSocket was constructed");

  act(() => {
    socket.emitClose(code);
  });
}

async function advanceReconnectDelay() {
  await act(async () => {
    await vi.advanceTimersToNextTimerAsync();
  });
}

describe("useCdpInput reconnects", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.clearAllMocks();
    MockWebSocket.instances = [];
    vi.stubGlobal("WebSocket", MockWebSocket);
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it.each([1001, 1005, 1006, 1012, 4411])(
    "reconnects after a %i close and clears the notice on ready",
    async (code) => {
      const result = await renderInputHook();
      readyLatestSocket();
      expect(MockWebSocket.instances).toHaveLength(1);

      closeLatestSocket(code);
      expect(result.current.inputOutage).toBe("reconnecting");
      await advanceReconnectDelay();

      expect(MockWebSocket.instances).toHaveLength(2);
      expect(result.current.inputOutage).toBe("reconnecting");
      readyLatestSocket();
      expect(result.current.inputOutage).toBeNull();
    },
  );

  it("restores control after 1012 but requires a fresh choice after 4411 or in another browser", async () => {
    const { result, rerender } = renderHook(
      ({ inputWsUrl }) =>
        useCdpInput({
          clientId: "client-test",
          inputWsUrl,
          interactive: true,
          pictureShown: true,
          viewportWidth: 1280,
          viewportHeight: 720,
        }),
      { initialProps: { inputWsUrl: "wss://input.test/a" } },
    );
    await advanceReconnectDelay();
    readyLatestSocket();
    act(() => {
      result.current.setUserIsControlling(true);
    });
    const takeControl = JSON.stringify({ kind: "take-control" });
    expect(latestSocketSend().mock.calls).toEqual([[takeControl]]);

    closeLatestSocket(1012);
    expect(result.current.userIsControlling).toBe(false);
    // The protocol alone means the token fetch failed.
    mocks.getWebSocketProtocols.mockResolvedValueOnce(["skyvern.v1"]);
    await advanceReconnectDelay();
    expect(MockWebSocket.instances).toHaveLength(1);
    await advanceReconnectDelay();
    expect(MockWebSocket.instances).toHaveLength(2);
    expect(result.current.userIsControlling).toBe(false);
    readyLatestSocket();
    expect(result.current.userIsControlling).toBe(true);
    expect(latestSocketSend().mock.calls).toEqual([[takeControl]]);

    closeLatestSocket(4411);
    await advanceReconnectDelay();
    readyLatestSocket();
    expect(result.current.userIsControlling).toBe(false);
    expect(latestSocketSend().mock.calls).toEqual([]);

    act(() => {
      result.current.setUserIsControlling(true);
    });
    expect(result.current.userIsControlling).toBe(true);
    expect(latestSocketSend().mock.calls).toEqual([[takeControl]]);

    closeLatestSocket(1012);
    rerender({ inputWsUrl: "wss://input.test/b" });
    await advanceReconnectDelay();
    readyLatestSocket();
    expect(result.current.userIsControlling).toBe(false);
    expect(latestSocketSend().mock.calls).toEqual([]);
  });

  it.each([
    [1000, "lost"],
    [1002, "lost"],
    [4403, "lost"],
    [4404, null],
    [4409, null],
  ])(
    "stops after a %i close and tells a viewer who had input: %s",
    async (code, outage) => {
      const result = await renderInputHook();
      readyLatestSocket();
      closeLatestSocket(code);
      await advanceReconnectDelay();
      expect(MockWebSocket.instances).toHaveLength(1);
      expect(result.current.inputOutage).toBe(outage);

      const viewer = await renderInputHook();
      closeLatestSocket(code);
      await advanceReconnectDelay();
      expect(MockWebSocket.instances).toHaveLength(2);
      expect(viewer.current.inputOutage).toBeNull();
    },
  );

  // Uses 4410, not 4411: the cap only bites when the server never reaches "ready", which resets the
  // counter. 4410 is the setup-time close, so repeated failures without "ready" is its real shape.
  it("stops reconnecting after five attempts that never reach ready", async () => {
    const result = await renderInputHook();
    const startedAt = Date.now();

    for (let attempt = 0; attempt < 5; attempt += 1) {
      closeLatestSocket(4410);
      await advanceReconnectDelay();
    }
    expect(MockWebSocket.instances).toHaveLength(6);
    // A slower restart than this brings the picture back without the input.
    expect(Date.now() - startedAt).toBe(30_000);

    closeLatestSocket(4410);
    expect(result.current.inputOutage).toBe("lost");
    await advanceReconnectDelay();
    expect(MockWebSocket.instances).toHaveLength(6);
  });

  it("resets its five-attempt budget only after the fresh socket is ready", async () => {
    await renderInputHook();

    for (let attempt = 0; attempt < 4; attempt += 1) {
      closeLatestSocket(4410);
      await advanceReconnectDelay();
    }
    expect(MockWebSocket.instances).toHaveLength(5);

    act(() => {
      MockWebSocket.instances[MockWebSocket.instances.length - 1]!.emitMessage(
        JSON.stringify({ kind: "ready" }),
      );
    });
    for (let attempt = 0; attempt < 5; attempt += 1) {
      closeLatestSocket(4410);
      await advanceReconnectDelay();
    }
    expect(MockWebSocket.instances).toHaveLength(10);

    closeLatestSocket(4410);
    await advanceReconnectDelay();
    expect(MockWebSocket.instances).toHaveLength(10);
  });
});

describe("useCdpInput wheel handling", () => {
  let animationFrameCallback: FrameRequestCallback | undefined;
  let nextAnimationFrameId: number;
  let requestAnimationFrame: ReturnType<typeof vi.fn>;
  let cancelAnimationFrame: ReturnType<typeof vi.fn>;

  beforeEach(() => {
    vi.clearAllMocks();
    MockWebSocket.instances = [];
    vi.stubGlobal("WebSocket", MockWebSocket);
    nextAnimationFrameId = 1;
    requestAnimationFrame = vi.fn((callback: FrameRequestCallback) => {
      animationFrameCallback = callback;
      return nextAnimationFrameId++;
    });
    vi.stubGlobal("requestAnimationFrame", requestAnimationFrame);
    cancelAnimationFrame = vi.fn();
    vi.stubGlobal("cancelAnimationFrame", cancelAnimationFrame);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("coalesces wheel events within one animation frame", async () => {
    const { container } = await renderWheelInputHook();
    expect(requestAnimationFrame).not.toHaveBeenCalled();
    const first = new WheelEvent("wheel", {
      clientX: 100,
      clientY: 200,
      deltaX: 1.2,
      deltaY: 2.4,
      ctrlKey: true,
      cancelable: true,
    });
    const second = new WheelEvent("wheel", {
      clientX: 300,
      clientY: 400,
      deltaX: 2.4,
      deltaY: 3.2,
      shiftKey: true,
      cancelable: true,
    });

    container.dispatchEvent(first);
    container.dispatchEvent(second);

    expect(first.defaultPrevented).toBe(true);
    expect(second.defaultPrevented).toBe(true);
    expect(requestAnimationFrame).toHaveBeenCalledOnce();
    expect(latestSocketSend()).not.toHaveBeenCalled();

    act(() => {
      animationFrameCallback?.(16);
    });

    expect(latestSocketSend()).toHaveBeenCalledOnce();
    expect(latestSocketSend()).toHaveBeenCalledWith(
      JSON.stringify({
        type: "wheelEvent",
        x: 300,
        y: 400,
        deltaX: 4,
        deltaY: 6,
        modifiers: 8,
      }),
    );
    expect(requestAnimationFrame).toHaveBeenCalledOnce();
  });

  it("cancels a pending wheel animation frame on cleanup", async () => {
    const { container, unmount } = await renderWheelInputHook();
    container.dispatchEvent(
      new WheelEvent("wheel", {
        clientX: 100,
        clientY: 200,
        deltaY: 1,
        cancelable: true,
      }),
    );

    unmount();

    expect(cancelAnimationFrame).toHaveBeenCalledWith(1);
  });
});

describe("useCdpInput mouse move handling", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(1000);
    vi.clearAllMocks();
    MockWebSocket.instances = [];
    vi.stubGlobal("WebSocket", MockWebSocket);
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it("forwards uncongested mouse moves at native event rate", async () => {
    const result = await renderControllingInputHook();
    const send = latestSocketSend();
    send.mockClear();

    for (const [x, y] of [
      [100, 200],
      [300, 400],
      [500, 600],
    ] as const) {
      act(() => {
        result.current.handlers.handleMouseMove(fakeMouseEvent(x, y));
        vi.advanceTimersByTime(5);
      });
    }

    expect(send).toHaveBeenCalledTimes(3);
  });

  it("coalesces congested mouse moves to the latest move per frame", async () => {
    let animationFrameCallback: FrameRequestCallback | undefined;
    const requestAnimationFrame = vi.fn((callback: FrameRequestCallback) => {
      animationFrameCallback = callback;
      return 1;
    });
    vi.stubGlobal("requestAnimationFrame", requestAnimationFrame);
    const result = await renderControllingInputHook();
    const socket = MockWebSocket.instances[0]!;
    socket.bufferedAmount = 64 * 1024 + 1;
    socket.send.mockClear();

    act(() => {
      result.current.handlers.handleMouseMove(fakeMouseEvent(100, 200));
      result.current.handlers.handleMouseMove(fakeMouseEvent(300, 400));
      result.current.handlers.handleMouseMove(fakeMouseEvent(500, 600));
    });

    expect(requestAnimationFrame).toHaveBeenCalledOnce();
    expect(socket.send).not.toHaveBeenCalled();

    act(() => {
      animationFrameCallback?.(16);
    });

    expect(socket.send).toHaveBeenCalledOnce();
    expect(socket.send).toHaveBeenCalledWith(
      JSON.stringify({
        type: "mouseEvent",
        eventType: "mouseMoved",
        x: 500,
        y: 600,
        button: "none",
        buttons: 0,
        clickCount: 0,
        modifiers: 0,
      }),
    );

    socket.bufferedAmount = 0;
    act(() => {
      result.current.handlers.handleMouseMove(fakeMouseEvent(700, 650));
    });

    expect(socket.send).toHaveBeenCalledTimes(2);
    expect(socket.send).toHaveBeenLastCalledWith(
      JSON.stringify({
        type: "mouseEvent",
        eventType: "mouseMoved",
        x: 700,
        y: 650,
        button: "none",
        buttons: 0,
        clickCount: 0,
        modifiers: 0,
      }),
    );
    expect(requestAnimationFrame).toHaveBeenCalledOnce();

    socket.bufferedAmount = 64 * 1024 + 1;
    act(() => {
      result.current.handlers.handleMouseMove(fakeMouseEvent(800, 700));
      result.current.handlers.handleMouseDown(
        fakeMouseEvent({ clientX: 900, clientY: 700, buttons: 1 }),
      );
    });

    expect(socket.send).toHaveBeenCalledTimes(3);
    expect(socket.send).toHaveBeenLastCalledWith(
      JSON.stringify({
        type: "mouseEvent",
        eventType: "mousePressed",
        x: 900,
        y: 700,
        button: "left",
        buttons: 1,
        clickCount: 1,
        modifiers: 0,
      }),
    );

    act(() => {
      animationFrameCallback?.(32);
    });

    expect(socket.send).toHaveBeenCalledTimes(3);

    // A drag released outside the frame must not be followed by its queued, still-pressed move.
    act(() => {
      result.current.handlers.handleMouseMove({
        ...fakeMouseEvent(950, 700),
        buttons: 1,
      } as unknown as React.MouseEvent<HTMLImageElement>);
      window.dispatchEvent(new MouseEvent("mouseup", { button: 0 }));
    });
    act(() => {
      animationFrameCallback?.(48);
    });

    expect(socket.send).toHaveBeenCalledTimes(4);
    expect(JSON.parse(socket.send.mock.lastCall![0])).toMatchObject({
      eventType: "mouseReleased",
      x: 950,
      y: 700,
    });
  });
});

describe("useCdpInput key handling", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.clearAllMocks();
    MockWebSocket.instances = [];
    vi.stubGlobal("WebSocket", MockWebSocket);
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  // SKY-13682: Delete (and every other non-printable key - Backspace, Enter, arrows, ...) was a
  // no-op in the remote page. CDP's Input.dispatchKeyEvent only performs the default edit action
  // when non-printable keys carry a windowsVirtualKeyCode, dispatched as eventType "rawKeyDown".
  it.each([
    ["@", "KeyQ", true, "keyDown", "@"],
    ["ł", "KeyL", true, "keyDown", "ł"],
    ["q", "KeyQ", false, "rawKeyDown", ""],
  ])(
    "preserves AltGr text and Ctrl shortcuts for %s",
    async (key, code, altKey, eventType, text) => {
      const result = await renderControllingInputHook();

      act(() => {
        result.current.handlers.handleKeyDown(
          fakeKeyboardEvent(key, code, { ctrlKey: true, altKey }),
        );
      });

      expect(
        JSON.parse(latestSocketSend().mock.calls.at(-1)![0]),
      ).toMatchObject({
        type: "keyEvent",
        eventType,
        key,
        text,
        modifiers: altKey ? 3 : 2,
      });
    },
  );

  it("sends windowsVirtualKeyCode and eventType rawKeyDown for Delete", async () => {
    const result = await renderControllingInputHook();

    act(() => {
      result.current.handlers.handleKeyDown(
        fakeKeyboardEvent("Delete", "Delete"),
      );
    });

    const send = latestSocketSend();
    expect(send).toHaveBeenCalledWith(
      JSON.stringify({
        type: "keyEvent",
        eventType: "rawKeyDown",
        key: "Delete",
        code: "Delete",
        text: "",
        modifiers: 0,
        windowsVirtualKeyCode: 46,
        commands: ["deleteForward"],
      }),
    );
  });

  it("sends windowsVirtualKeyCode and eventType rawKeyDown for Backspace", async () => {
    const result = await renderControllingInputHook();

    act(() => {
      result.current.handlers.handleKeyDown(
        fakeKeyboardEvent("Backspace", "Backspace"),
      );
    });

    const send = latestSocketSend();
    expect(send).toHaveBeenCalledWith(
      JSON.stringify({
        type: "keyEvent",
        eventType: "rawKeyDown",
        key: "Backspace",
        code: "Backspace",
        text: "",
        modifiers: 0,
        windowsVirtualKeyCode: 8,
        commands: ["deleteBackward"],
      }),
    );
  });

  // Numpad Delete with NumLock off reports key "Delete" (same as the main Delete key) with a
  // different `code`; the vk lookup keys off `key` first so both resolve to the same edit action.
  it("resolves numpad Delete (NumLock off) the same as the main Delete key", async () => {
    const result = await renderControllingInputHook();

    act(() => {
      result.current.handlers.handleKeyDown(
        fakeKeyboardEvent("Delete", "NumpadDecimal"),
      );
    });

    const send = latestSocketSend();
    expect(send).toHaveBeenCalledWith(
      JSON.stringify({
        type: "keyEvent",
        eventType: "rawKeyDown",
        key: "Delete",
        code: "NumpadDecimal",
        text: "",
        modifiers: 0,
        windowsVirtualKeyCode: 46,
        commands: ["deleteForward"],
      }),
    );
  });

  it("still sends printable text entry as keyDown with no windowsVirtualKeyCode", async () => {
    const result = await renderControllingInputHook();

    act(() => {
      result.current.handlers.handleKeyDown(fakeKeyboardEvent("a", "KeyA"));
    });

    const send = latestSocketSend();
    expect(send).toHaveBeenCalledWith(
      JSON.stringify({
        type: "keyEvent",
        eventType: "keyDown",
        key: "a",
        code: "KeyA",
        text: "a",
        modifiers: 0,
      }),
    );
  });

  it("includes windowsVirtualKeyCode on keyUp for non-printable keys", async () => {
    const result = await renderControllingInputHook();

    act(() => {
      result.current.handlers.handleKeyUp(
        fakeKeyboardEvent("Delete", "Delete"),
      );
    });

    const send = latestSocketSend();
    expect(send).toHaveBeenCalledWith(
      JSON.stringify({
        type: "keyEvent",
        eventType: "keyUp",
        key: "Delete",
        code: "Delete",
        modifiers: 0,
        windowsVirtualKeyCode: 46,
      }),
    );
  });

  it("sends selectAll instead of printable text for Command+A", async () => {
    const result = await renderControllingInputHook();

    act(() => {
      result.current.handlers.handleKeyDown(
        fakeKeyboardEvent("a", "KeyA", { metaKey: true }),
      );
    });

    expect(latestSocketSend()).toHaveBeenCalledWith(
      JSON.stringify({
        type: "keyEvent",
        eventType: "rawKeyDown",
        key: "a",
        code: "KeyA",
        text: "",
        modifiers: 4,
        commands: ["selectAll"],
      }),
    );
  });

  it("maps Command+ArrowLeft to the macOS line-boundary command", async () => {
    const result = await renderControllingInputHook();

    act(() => {
      result.current.handlers.handleKeyDown(
        fakeKeyboardEvent("ArrowLeft", "ArrowLeft", { metaKey: true }),
      );
    });

    expect(latestSocketSend()).toHaveBeenCalledWith(
      JSON.stringify({
        type: "keyEvent",
        eventType: "rawKeyDown",
        key: "ArrowLeft",
        code: "ArrowLeft",
        text: "",
        modifiers: 4,
        windowsVirtualKeyCode: 37,
        commands: ["moveToLeftEndOfLine"],
      }),
    );
  });

  it("maps Command+Shift+ArrowRight to line selection", async () => {
    const result = await renderControllingInputHook();

    act(() => {
      result.current.handlers.handleKeyDown(
        fakeKeyboardEvent("ArrowRight", "ArrowRight", {
          metaKey: true,
          shiftKey: true,
        }),
      );
    });

    expect(latestSocketSend()).toHaveBeenCalledWith(
      JSON.stringify({
        type: "keyEvent",
        eventType: "rawKeyDown",
        key: "ArrowRight",
        code: "ArrowRight",
        text: "",
        modifiers: 12,
        windowsVirtualKeyCode: 39,
        commands: ["moveToRightEndOfLineAndModifySelection"],
      }),
    );
  });

  it("maps Option+ArrowLeft to word-boundary movement", async () => {
    const result = await renderControllingInputHook();

    act(() => {
      result.current.handlers.handleKeyDown(
        fakeKeyboardEvent("ArrowLeft", "ArrowLeft", { altKey: true }),
      );
    });

    expect(latestSocketSend()).toHaveBeenCalledWith(
      JSON.stringify({
        type: "keyEvent",
        eventType: "rawKeyDown",
        key: "ArrowLeft",
        code: "ArrowLeft",
        text: "",
        modifiers: 1,
        windowsVirtualKeyCode: 37,
        commands: ["moveWordLeft"],
      }),
    );
  });

  it("maps Option+Shift+ArrowRight to word selection", async () => {
    const result = await renderControllingInputHook();

    act(() => {
      result.current.handlers.handleKeyDown(
        fakeKeyboardEvent("ArrowRight", "ArrowRight", {
          altKey: true,
          shiftKey: true,
        }),
      );
    });

    expect(latestSocketSend()).toHaveBeenCalledWith(
      JSON.stringify({
        type: "keyEvent",
        eventType: "rawKeyDown",
        key: "ArrowRight",
        code: "ArrowRight",
        text: "",
        modifiers: 9,
        windowsVirtualKeyCode: 39,
        commands: ["moveWordRightAndModifySelection"],
      }),
    );
  });

  it("maps Option+Enter to newline insertion", async () => {
    const result = await renderControllingInputHook();

    act(() => {
      result.current.handlers.handleKeyDown(
        fakeKeyboardEvent("Enter", "Enter", { altKey: true }),
      );
    });

    expect(latestSocketSend()).toHaveBeenCalledWith(
      JSON.stringify({
        type: "keyEvent",
        eventType: "rawKeyDown",
        key: "Enter",
        code: "Enter",
        text: "",
        modifiers: 1,
        windowsVirtualKeyCode: 13,
        commands: ["insertNewline"],
      }),
    );
  });

  it("sends insertNewline for Shift+Enter", async () => {
    const result = await renderControllingInputHook();

    act(() => {
      result.current.handlers.handleKeyDown(
        fakeKeyboardEvent("Enter", "Enter", { shiftKey: true }),
      );
    });

    expect(latestSocketSend()).toHaveBeenCalledWith(
      JSON.stringify({
        type: "keyEvent",
        eventType: "rawKeyDown",
        key: "Enter",
        code: "Enter",
        text: "",
        modifiers: 8,
        windowsVirtualKeyCode: 13,
        commands: ["insertNewline"],
      }),
    );
  });

  it("copies through direct CDP when no recording callback is present", async () => {
    const result = await renderControllingInputHook();
    act(() => {
      MockWebSocket.instances
        .at(-1)
        ?.emitMessage(JSON.stringify({ kind: "ready", clipboard: true }));
    });

    act(() => {
      result.current.handlers.handleKeyDown(
        fakeKeyboardEvent("c", "KeyC", { metaKey: true }),
      );
    });

    expect(latestSocketSend()).toHaveBeenLastCalledWith(
      JSON.stringify({ type: "copySelection" }),
    );

    act(() => {
      MockWebSocket.instances
        .at(-1)
        ?.emitMessage(
          JSON.stringify({ kind: "copied-text", text: "selected remotely" }),
        );
    });
    expect(mocks.copyText).toHaveBeenCalledWith("selected remotely");
  });

  it("copies through the recording callback when one is present", async () => {
    const onClipboardCopy = vi.fn();
    const result = await renderControllingInputHook({ onClipboardCopy });
    const send = latestSocketSend();
    send.mockClear();

    act(() => {
      result.current.handlers.handleKeyDown(
        fakeKeyboardEvent("c", "KeyC", { metaKey: true }),
      );
    });

    expect(onClipboardCopy).toHaveBeenCalledOnce();
    expect(send).not.toHaveBeenCalled();
  });

  it("inserts text from a local paste event when no recording callback is present", async () => {
    const result = await renderControllingInputHook();
    const send = latestSocketSend();
    send.mockClear();
    const keyDown = fakeKeyboardEvent("v", "KeyV", { metaKey: true });

    act(() => {
      result.current.handlers.handleKeyDown(keyDown);
    });

    const pasteEvent = {
      clipboardData: {
        getData: vi.fn(() => "pasted locally"),
      },
      preventDefault: vi.fn(),
      stopPropagation: vi.fn(),
    } as unknown as React.ClipboardEvent;
    act(() => {
      result.current.handlers.handlePaste(pasteEvent);
    });

    expect(keyDown.preventDefault).not.toHaveBeenCalled();
    expect(send).toHaveBeenLastCalledWith(
      JSON.stringify({ type: "insertText", text: "pasted locally" }),
    );
    expect(pasteEvent.preventDefault).toHaveBeenCalled();
  });

  it("routes menu paste through the supplied clipboard callback", async () => {
    const onClipboardPaste = vi.fn();
    const result = await renderControllingInputHook({ onClipboardPaste });
    const send = latestSocketSend();
    send.mockClear();
    const pasteEvent = {
      target: document.createElement("div"),
      clipboardData: { getData: vi.fn(() => "menu paste") },
      preventDefault: vi.fn(),
      stopPropagation: vi.fn(),
    } as unknown as React.ClipboardEvent;

    act(() => result.current.handlers.handlePaste(pasteEvent));

    expect(onClipboardPaste).toHaveBeenCalledWith("menu paste");
    expect(send).not.toHaveBeenCalled();
    expect(pasteEvent.preventDefault).toHaveBeenCalled();
  });

  it("keeps paste into local editable fields local with or without a callback", async () => {
    for (const onClipboardPaste of [undefined, vi.fn()]) {
      const result = await renderControllingInputHook({ onClipboardPaste });
      const send = latestSocketSend();
      send.mockClear();
      const pasteEvent = {
        target: document.createElement("input"),
        clipboardData: { getData: vi.fn(() => "local URL") },
        preventDefault: vi.fn(),
        stopPropagation: vi.fn(),
      } as unknown as React.ClipboardEvent;

      act(() => result.current.handlers.handlePaste(pasteEvent));

      expect(send).not.toHaveBeenCalled();
      expect(pasteEvent.preventDefault).not.toHaveBeenCalled();
      if (onClipboardPaste) expect(onClipboardPaste).not.toHaveBeenCalled();
    }
  });

  it("preserves the pressed button mask while moving the mouse", async () => {
    const result = await renderControllingInputHook();

    act(() => {
      result.current.handlers.handleMouseDown(
        fakeMouseEvent({ clientX: 620, buttons: 1 }),
      );
      result.current.handlers.handleMouseMove(fakeMouseEvent({ buttons: 1 }));
    });

    expect(latestSocketSend()).toHaveBeenCalledWith(
      JSON.stringify({
        type: "mouseEvent",
        eventType: "mouseMoved",
        x: 640,
        y: 360,
        button: "left",
        buttons: 1,
        clickCount: 0,
        modifiers: 0,
      }),
    );
  });

  it("forwards the browser click count for double-click selection", async () => {
    const result = await renderControllingInputHook();

    act(() => {
      result.current.handlers.handleMouseDown(
        fakeMouseEvent({ button: 0, buttons: 1, detail: 2 }),
      );
      result.current.handlers.handleMouseUp(
        fakeMouseEvent({ button: 0, buttons: 0, detail: 2 }),
      );
    });

    expect(latestSocketSend()).toHaveBeenCalledWith(
      JSON.stringify({
        type: "mouseEvent",
        eventType: "mousePressed",
        x: 640,
        y: 360,
        button: "left",
        buttons: 1,
        clickCount: 2,
        modifiers: 0,
      }),
    );
  });

  it("pastes Cmd+V once from whichever of the paste event or the clipboard read comes first", async () => {
    const onClipboardPaste = vi.fn();
    const readText = vi.fn(async () => "permission-gated text");
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: { readText },
    });
    const onClipboardPasteError = vi.fn();
    const result = await renderControllingInputHook({
      onClipboardPaste,
      onClipboardPasteError,
    });
    const send = latestSocketSend();
    send.mockClear();
    const keyDown = fakeKeyboardEvent("v", "KeyV", { metaKey: true });
    const keyUp = fakeKeyboardEvent("v", "KeyV");
    const paste = new Event("paste", {
      bubbles: true,
      cancelable: true,
    }) as ClipboardEvent;
    Object.defineProperty(paste, "clipboardData", {
      value: { getData: () => "clipboard text" },
    });

    await act(async () => {
      result.current.handlers.handleKeyDown(keyDown);
      document.body.dispatchEvent(paste);
      await vi.advanceTimersByTimeAsync(250);
      result.current.handlers.handleKeyUp(keyUp);
    });

    expect(onClipboardPaste).toHaveBeenCalledTimes(1);
    expect(onClipboardPaste).toHaveBeenCalledWith("clipboard text");
    expect(readText).not.toHaveBeenCalled();
    expect(send).not.toHaveBeenCalled();
    expect(keyDown.preventDefault).not.toHaveBeenCalled();
    expect(paste.defaultPrevented).toBe(true);
    expect(keyUp.preventDefault).toHaveBeenCalled();

    // macOS order: the Edit menu's paste event arrives after the wait has already read the clipboard.
    const latePaste = new Event("paste", {
      bubbles: true,
      cancelable: true,
    }) as ClipboardEvent;
    Object.defineProperty(latePaste, "clipboardData", {
      value: { getData: () => "clipboard text" },
    });
    await act(async () => {
      result.current.handlers.handleKeyDown(
        fakeKeyboardEvent("v", "KeyV", { metaKey: true }),
      );
      await vi.advanceTimersByTimeAsync(250);
      document.body.dispatchEvent(latePaste);
    });

    expect(onClipboardPaste).toHaveBeenCalledTimes(2);
    expect(onClipboardPaste).toHaveBeenLastCalledWith("permission-gated text");
    expect(latePaste.defaultPrevented).toBe(true);

    // A denied clipboard read must leave the late paste event to deliver the text.
    readText.mockRejectedValueOnce(new Error("denied"));
    const deniedLatePaste = new Event("paste", {
      bubbles: true,
      cancelable: true,
    }) as ClipboardEvent;
    Object.defineProperty(deniedLatePaste, "clipboardData", {
      value: { getData: () => "late clipboard text" },
    });
    await act(async () => {
      result.current.handlers.handleKeyDown(
        fakeKeyboardEvent("v", "KeyV", { metaKey: true }),
      );
      await vi.advanceTimersByTimeAsync(250);
      document.body.dispatchEvent(deniedLatePaste);
      await vi.advanceTimersByTimeAsync(2000);
    });

    expect(onClipboardPaste).toHaveBeenCalledTimes(3);
    expect(onClipboardPaste).toHaveBeenLastCalledWith("late clipboard text");
    expect(onClipboardPasteError).not.toHaveBeenCalled();

    // A read still waiting on its prompt after the window must not paste again once a paste event has arrived.
    let resolveSlowRead: ((text: string) => void) | undefined;
    readText.mockImplementationOnce(
      () =>
        new Promise<string>((resolve) => {
          resolveSlowRead = resolve;
        }),
    );
    await act(async () => {
      result.current.handlers.handleKeyDown(
        fakeKeyboardEvent("v", "KeyV", { metaKey: true }),
      );
      await vi.advanceTimersByTimeAsync(250 + 2100);
      document.body.dispatchEvent(
        new Event("paste", { bubbles: true, cancelable: true }),
      );
      resolveSlowRead?.("slow clipboard text");
      await Promise.resolve();
    });

    expect(onClipboardPaste).toHaveBeenCalledTimes(3);

    // A paste into a local input (the URL bar) right after a fallback stays local.
    const urlBar = document.createElement("input");
    document.body.appendChild(urlBar);
    await act(async () => {
      result.current.handlers.handleKeyDown(
        fakeKeyboardEvent("v", "KeyV", { metaKey: true }),
      );
      await vi.advanceTimersByTimeAsync(250);
    });
    const localPaste = new Event("paste", {
      bubbles: true,
      cancelable: true,
    }) as ClipboardEvent;
    urlBar.dispatchEvent(localPaste);
    urlBar.remove();

    expect(onClipboardPaste).toHaveBeenCalledTimes(4);
    expect(localPaste.defaultPrevented).toBe(false);

    // Giving up control during the wait cancels the clipboard fallback.
    readText.mockClear();
    await act(async () => {
      result.current.handlers.handleKeyDown(
        fakeKeyboardEvent("v", "KeyV", { metaKey: true }),
      );
      result.current.setUserIsControlling(false);
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(250);
    });

    expect(readText).not.toHaveBeenCalled();
    expect(onClipboardPaste).toHaveBeenCalledTimes(4);
  });

  it("drops a clipboard read that resolves after recording callbacks are removed", async () => {
    let resolveClipboard: ((text: string) => void) | undefined;
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: {
        readText: vi.fn(
          () =>
            new Promise<string>((resolve) => {
              resolveClipboard = resolve;
            }),
        ),
      },
    });
    const onClipboardPaste = vi.fn();
    const { result, rerender } = renderHook(
      ({ paste }: { paste?: (text: string) => void }) =>
        useCdpInput({
          clientId: "client-test",
          inputWsUrl: "wss://input.test",
          interactive: true,
          pictureShown: true,
          viewportWidth: 1280,
          viewportHeight: 720,
          onClipboardPaste: paste,
        }),
      {
        initialProps: {
          paste: onClipboardPaste as ((text: string) => void) | undefined,
        },
      },
    );
    await act(async () => Promise.resolve());
    readyLatestSocket();
    act(() => result.current.setUserIsControlling(true));

    await act(async () => {
      result.current.handlers.handleKeyDown(
        fakeKeyboardEvent("v", "KeyV", { metaKey: true }),
      );
      await vi.advanceTimersByTimeAsync(250);
    });
    rerender({ paste: undefined });
    await act(async () => {
      resolveClipboard?.("late clipboard text");
      await Promise.resolve();
    });

    expect(onClipboardPaste).not.toHaveBeenCalled();
  });

  it("syncs Cmd+C and still delivers it to the page only when forwarding is on", async () => {
    for (const forwardCopyShortcut of [true, false]) {
      const onClipboardCopy = vi.fn();
      const result = await renderControllingInputHook({
        onClipboardCopy,
        forwardCopyShortcut,
      });
      const send = latestSocketSend();
      send.mockClear();

      act(() => {
        result.current.handlers.handleKeyDown(
          fakeKeyboardEvent("c", "KeyC", { metaKey: true }),
        );
        result.current.handlers.handleKeyUp(fakeKeyboardEvent("c", "KeyC"));
      });

      expect(onClipboardCopy).toHaveBeenCalledTimes(1);
      const sentCodes = send.mock.calls.map(
        (call) => JSON.parse(String(call[0])).code,
      );
      expect(sentCodes).toEqual(forwardCopyShortcut ? ["KeyC", "KeyC"] : []);
    }
  });

  it("forwards an ordinary key pair after intercepting a clipboard chord", async () => {
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: { readText: vi.fn(async () => "clipboard text") },
    });
    const result = await renderControllingInputHook({
      onClipboardPaste: vi.fn(),
    });
    const send = latestSocketSend();
    send.mockClear();

    await act(async () => {
      result.current.handlers.handleKeyDown(
        fakeKeyboardEvent("v", "KeyV", { metaKey: true }),
      );
      await vi.advanceTimersByTimeAsync(250);
      result.current.handlers.handleKeyUp(fakeKeyboardEvent("v", "KeyV"));
    });
    act(() => {
      result.current.handlers.handleKeyDown(fakeKeyboardEvent("v", "KeyV"));
      result.current.handlers.handleKeyUp(fakeKeyboardEvent("v", "KeyV"));
    });

    expect(send.mock.calls.map((call) => JSON.parse(String(call[0])))).toEqual([
      expect.objectContaining({ eventType: "keyDown", code: "KeyV" }),
      expect.objectContaining({ eventType: "keyUp", code: "KeyV" }),
    ]);
  });

  it("toggles the console on F12 without forwarding keyDown/keyUp when console is available", async () => {
    const onToggleConsole = vi.fn();
    const result = await renderControllingInputHook({ onToggleConsole });
    const socket = MockWebSocket.instances[0]!;
    act(() => {
      socket.emitMessage(JSON.stringify({ kind: "console", available: true }));
    });
    socket.send.mockClear();

    const keyDown = fakeKeyboardEvent("F12", "F12");
    const repeatDown = fakeKeyboardEvent("F12", "F12", { repeat: true });
    const keyUp = fakeKeyboardEvent("F12", "F12");

    act(() => {
      result.current.handlers.handleKeyDown(keyDown);
      result.current.handlers.handleKeyDown(repeatDown);
      result.current.handlers.handleKeyUp(keyUp);
    });

    expect(onToggleConsole).toHaveBeenCalledTimes(1);
    expect(keyDown.preventDefault).toHaveBeenCalled();
    expect(keyUp.preventDefault).toHaveBeenCalled();
    expect(socket.send).not.toHaveBeenCalled();
  });

  it("still forwards F12 to the remote page when console is unavailable", async () => {
    const onToggleConsole = vi.fn();
    const result = await renderControllingInputHook({ onToggleConsole });
    const socket = MockWebSocket.instances[0]!;
    socket.send.mockClear();

    act(() => {
      result.current.handlers.handleKeyDown(fakeKeyboardEvent("F12", "F12"));
      result.current.handlers.handleKeyUp(fakeKeyboardEvent("F12", "F12"));
    });

    expect(onToggleConsole).not.toHaveBeenCalled();
    expect(
      socket.send.mock.calls.map((call) => JSON.parse(String(call[0]))),
    ).toEqual([
      expect.objectContaining({ eventType: "rawKeyDown", code: "F12" }),
      expect.objectContaining({ eventType: "keyUp", code: "F12" }),
    ]);
  });
});

describe("useCdpInput navigate", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.clearAllMocks();
    MockWebSocket.instances = [];
    vi.stubGlobal("WebSocket", MockWebSocket);
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it("does not send a navigateEvent when the user has not taken control", async () => {
    const { result } = renderHook(() =>
      useCdpInput({
        clientId: "client-test",
        inputWsUrl: "wss://input.test",
        interactive: true,
        pictureShown: true,
        viewportWidth: 1280,
        viewportHeight: 720,
      }),
    );
    await act(async () => {
      await Promise.resolve();
    });
    readyLatestSocket();
    const socket = MockWebSocket.instances[0]!;
    socket.send.mockClear();

    act(() => {
      result.current.navigate("https://example.com");
    });

    expect(socket.send).not.toHaveBeenCalled();
  });

  it("sends a navigateEvent over the existing input socket once controlling", async () => {
    const { result } = renderHook(() =>
      useCdpInput({
        clientId: "client-test",
        inputWsUrl: "wss://input.test",
        interactive: true,
        pictureShown: true,
        viewportWidth: 1280,
        viewportHeight: 720,
      }),
    );
    await act(async () => {
      await Promise.resolve();
    });
    readyLatestSocket();
    act(() => {
      result.current.setUserIsControlling(true);
    });
    const socket = MockWebSocket.instances[0]!;
    socket.send.mockClear();

    act(() => {
      result.current.navigate("https://example.com");
    });

    expect(socket.send).toHaveBeenCalledWith(
      JSON.stringify({ type: "navigateEvent", url: "https://example.com" }),
    );
    expect(MockWebSocket.instances).toHaveLength(1);
  });

  it("surfaces a navigate-error message the server sends back", async () => {
    const { result } = renderHook(() =>
      useCdpInput({
        clientId: "client-test",
        inputWsUrl: "wss://input.test",
        interactive: true,
        pictureShown: true,
        viewportWidth: 1280,
        viewportHeight: 720,
      }),
    );
    await act(async () => {
      await Promise.resolve();
    });
    readyLatestSocket();
    expect(result.current.navigateError).toBeNull();

    const socket = MockWebSocket.instances[0]!;
    act(() => {
      socket.emitMessage(
        JSON.stringify({ kind: "navigate-error", reason: "blocked" }),
      );
    });

    expect(result.current.navigateError).toBeTruthy();
  });

  it("clears a stale navigateError when control is ceded", async () => {
    const { result } = renderHook(() =>
      useCdpInput({
        clientId: "client-test",
        inputWsUrl: "wss://input.test",
        interactive: true,
        pictureShown: true,
        viewportWidth: 1280,
        viewportHeight: 720,
      }),
    );
    await act(async () => {
      await Promise.resolve();
    });
    readyLatestSocket();
    act(() => {
      result.current.setUserIsControlling(true);
    });
    const socket = MockWebSocket.instances[0]!;
    act(() => {
      socket.emitMessage(
        JSON.stringify({ kind: "navigate-error", reason: "blocked" }),
      );
    });
    expect(result.current.navigateError).toBeTruthy();

    act(() => {
      result.current.setUserIsControlling(false);
    });

    expect(result.current.navigateError).toBeNull();
  });

  it("clears a stale navigateError on reconnect (fresh ready message)", async () => {
    const { result } = renderHook(() =>
      useCdpInput({
        clientId: "client-test",
        inputWsUrl: "wss://input.test",
        interactive: true,
        pictureShown: true,
        viewportWidth: 1280,
        viewportHeight: 720,
      }),
    );
    await act(async () => {
      await Promise.resolve();
    });
    readyLatestSocket();
    const socket = MockWebSocket.instances[0]!;
    act(() => {
      socket.emitMessage(
        JSON.stringify({ kind: "navigate-error", reason: "blocked" }),
      );
    });
    expect(result.current.navigateError).toBeTruthy();

    closeLatestSocket(1006);
    await advanceReconnectDelay();
    readyLatestSocket();

    expect(MockWebSocket.instances).toHaveLength(2);
    expect(result.current.navigateError).toBeNull();
  });
});
