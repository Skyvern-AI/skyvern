import { createHash, randomBytes } from "node:crypto";
import { createServer, type Server } from "node:http";
import { createConnection, type AddressInfo, type Socket } from "node:net";
import type { Duplex } from "node:stream";
import { act, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { useSettingsStore } from "@/store/SettingsStore";
import { useRecordingLauncherStore } from "@/store/useRecordingLauncherStore";
import { getWebSocketProtocols } from "@/util/env";
import {
  FakeStreamSocket,
  SCREENCAST_PATH,
  socketsAt,
  stubAnimationFrame,
} from "@/testUtils/fakeStreamSocket";
import {
  STREAM_MAX_RECONNECT_DELAY_MS,
  isTerminalStreamStatus,
  shouldReconnectStream,
} from "@/routes/streaming/streamLifecycle";
import { BrowserSessionStream } from "./BrowserSessionStream";
import { diagnosticForStatus } from "./BrowserSessionStream.utils";

const env = vi.hoisted(() => ({
  wssBaseUrl: "ws://127.0.0.1:8000/api/v1",
}));

const cdpInputState = vi.hoisted(() => ({
  viewportWidth: 0,
  viewportHeight: 0,
  clipboardPasteEnabled: false,
  clipboardCopyEnabled: false,
  onClipboardPaste: undefined as ((text: string) => void) | undefined,
  userIsControlling: false,
  inputReady: false,
  setUserIsControlling: undefined as ((value: boolean) => void) | undefined,
  onInput: undefined as (() => void) | undefined,
}));

const interactiveStreamState = vi.hoisted(() => ({
  onNavigate: undefined as ((url: string) => void) | undefined,
  onHistoryNavigate: undefined as ((action: unknown) => void) | undefined,
  showControlButtons: false,
}));

const api = vi.hoisted(() => ({
  get: vi.fn(async () => ({ data: {} })),
}));

vi.mock("@/api/AxiosClient", () => ({
  getClient: async () => ({ get: api.get }),
}));

vi.mock("@/util/env", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/util/env")>()),
  get newWssBaseUrl() {
    return env.wssBaseUrl;
  },
  getWebSocketProtocols: vi.fn(async () => ["skyvern.v1", "apikey.test"]),
}));

vi.mock("@/hooks/useCredentialGetter", () => {
  // Stable identity: the stream effect keys on it, and a fresh function per
  // render would tear the socket down and clear the frame on every state change.
  const credentialGetter = async () => null;
  return { useCredentialGetter: () => credentialGetter };
});

vi.mock("@/routes/streaming/useCdpInput", async (importOriginal) => {
  const actual =
    await importOriginal<typeof import("@/routes/streaming/useCdpInput")>();
  return {
    ...actual,
    useCdpInput: (options: Parameters<typeof actual.useCdpInput>[0]) => {
      const { viewportWidth, viewportHeight } = options;
      cdpInputState.viewportWidth = viewportWidth;
      cdpInputState.viewportHeight = viewportHeight;
      cdpInputState.clipboardPasteEnabled = Boolean(options.onClipboardPaste);
      cdpInputState.clipboardCopyEnabled = Boolean(options.onClipboardCopy);
      cdpInputState.onClipboardPaste = options.onClipboardPaste;
      cdpInputState.onInput = options.onInput;
      const result = actual.useCdpInput(options);
      cdpInputState.userIsControlling = result.userIsControlling;
      cdpInputState.inputReady = result.inputReady;
      cdpInputState.setUserIsControlling = result.setUserIsControlling;
      return result;
    },
  };
});

vi.mock("@/routes/streaming/InteractiveStreamView", () => ({
  InteractiveStreamView: ({
    streamImgSrc,
    currentUrl,
    showControlButtons,
    userIsControlling,
    onNavigate,
    onHistoryNavigate,
    containerRef,
    handlers,
  }: {
    streamImgSrc: string;
    currentUrl?: string;
    showControlButtons: boolean;
    userIsControlling: boolean;
    onNavigate?: (url: string) => void;
    onHistoryNavigate?: (action: unknown) => void;
    containerRef?: React.RefObject<HTMLDivElement>;
    handlers?: {
      handleKeyDown: (e: React.KeyboardEvent) => void;
      handleKeyUp: (e: React.KeyboardEvent) => void;
    };
  }) => {
    interactiveStreamState.onNavigate = onNavigate;
    interactiveStreamState.onHistoryNavigate = onHistoryNavigate;
    interactiveStreamState.showControlButtons = showControlButtons;
    return (
      <div
        ref={containerRef}
        tabIndex={0}
        onKeyDown={handlers?.handleKeyDown}
        onKeyUp={handlers?.handleKeyUp}
      >
        <div
          data-frame={streamImgSrc}
          data-url={currentUrl}
          data-testid="stream-frame"
        />
        {showControlButtons && userIsControlling && (
          <button type="button">stop controlling</button>
        )}
      </div>
    );
  },
}));

const messageSockets = (browserSessionId: string) =>
  FakeStreamSocket.instances.filter((socket) =>
    socket.url.includes(`/stream/messages/browser_session/${browserSessionId}`),
  );

const sentMessages = (socket: FakeStreamSocket) =>
  socket.send.mock.calls.map((call) => JSON.parse(String(call[0])));

class DisconnectingWebSocketServer {
  private readonly server: Server;
  private readonly sockets: Duplex[] = [];
  private readonly waiters: Array<() => void> = [];

  constructor() {
    this.server = createServer();
    this.server.on("upgrade", (request, socket) => {
      const key = request.headers["sec-websocket-key"];
      if (typeof key !== "string") {
        socket.destroy();
        return;
      }
      const accept = createHash("sha1")
        .update(`${key}258EAFA5-E914-47DA-95CA-C5AB0DC85B11`)
        .digest("base64");
      socket.write(
        `HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: ${accept}\r\n\r\n`,
      );
      this.sockets.push(socket);
      this.waiters.splice(0).forEach((resolve) => resolve());
    });
  }

  async start() {
    await new Promise<void>((resolve) =>
      this.server.listen(0, "127.0.0.1", resolve),
    );
    return (this.server.address() as AddressInfo).port;
  }

  async waitForConnections(count: number) {
    while (this.sockets.length < count) {
      await new Promise<void>((resolve, reject) => {
        const timeout = setTimeout(
          () => reject(new Error(`Expected ${count} WebSocket connections`)),
          3000,
        );
        this.waiters.push(() => {
          clearTimeout(timeout);
          resolve();
        });
      });
    }
  }

  disconnectLatest() {
    this.sockets[this.sockets.length - 1]?.destroy();
  }

  async stop() {
    this.sockets.forEach((socket) => socket.destroy());
    await new Promise<void>((resolve) => this.server.close(() => resolve()));
  }
}

class TransportWebSocket {
  static readonly OPEN = 1;

  readyState = 0;
  private readonly listeners: Record<string, Array<(event: unknown) => void>> =
    {};
  private readonly socket: Socket;
  private closedByClient = false;
  private upgraded = false;

  constructor(rawUrl: string) {
    const url = new URL(rawUrl);
    this.socket = createConnection(
      { host: url.hostname, port: Number(url.port) },
      () => {
        const key = randomBytes(16).toString("base64");
        this.socket.write(
          `GET ${url.pathname}${url.search} HTTP/1.1\r\nHost: ${url.host}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: ${key}\r\nSec-WebSocket-Version: 13\r\n\r\n`,
        );
      },
    );
    this.socket.on("data", (data) => {
      if (!this.upgraded && data.toString().startsWith("HTTP/1.1 101")) {
        this.upgraded = true;
        this.readyState = TransportWebSocket.OPEN;
        this.emit("open", {});
      }
    });
    this.socket.on("error", () => this.emit("error", {}));
    this.socket.on("close", () => {
      this.readyState = 3;
      this.emit("close", {
        code: this.closedByClient ? 1000 : 1006,
        reason: "",
      });
    });
  }

  addEventListener(type: string, listener: (event: unknown) => void) {
    this.listeners[type] = [...(this.listeners[type] ?? []), listener];
  }

  close() {
    this.closedByClient = true;
    this.socket.destroy();
  }

  private emit(type: string, event: unknown) {
    for (const listener of this.listeners[type] ?? []) {
      listener(event);
    }
  }
}

describe("isTerminalStreamStatus", () => {
  it("identifies terminal stream statuses", () => {
    expect(isTerminalStreamStatus("not_found")).toBe(true);
    expect(isTerminalStreamStatus("session_expired")).toBe(true);
    expect(isTerminalStreamStatus("running")).toBe(false);
  });
});

describe("diagnosticForStatus", () => {
  it("does not describe an expired session as a browser launch failure", () => {
    const expired = diagnosticForStatus("session_expired");
    const launchTimeout = diagnosticForStatus("timeout");

    expect(expired.title).not.toBe(launchTimeout.title);
    expect(expired.hint).not.toMatch(/backend logs/);
    expect(expired.pending).toBeFalsy();
  });

  it("reads a completed session as a success, not as a failure (SKY-13727)", () => {
    const completed = diagnosticForStatus("completed");

    expect(completed.tone).toBe("success");
    expect(completed.title).not.toBe(diagnosticForStatus("failed").title);
    expect(
      `${completed.title} ${completed.detail} ${completed.hint}`,
    ).not.toMatch(/wandered off|failed|error|lost|gone/i);
  });
});

describe("BrowserSessionStream terminal statuses", () => {
  beforeEach(() => {
    stubAnimationFrame();
    cdpInputState.setUserIsControlling = undefined;
    useRecordingLauncherStore.setState(
      useRecordingLauncherStore.getInitialState(),
    );
    interactiveStreamState.onNavigate = undefined;
    interactiveStreamState.onHistoryNavigate = undefined;
    interactiveStreamState.showControlButtons = false;
    Object.defineProperty(window, "WebSocket", {
      configurable: true,
      value: FakeStreamSocket,
    });
    Object.defineProperty(globalThis, "WebSocket", {
      configurable: true,
      value: FakeStreamSocket,
    });
  });

  afterEach(() => {
    FakeStreamSocket.instances.length = 0;
    vi.clearAllMocks();
    vi.unstubAllGlobals();
  });

  it("replaces the last frame with the completed panel (SKY-13727)", async () => {
    render(<BrowserSessionStream browserSessionId="pbs_test" />);

    await waitFor(() => expect(FakeStreamSocket.instances).toHaveLength(1));
    const socket = FakeStreamSocket.instances[0]!;

    act(() => {
      socket.emitStreamMessage({ status: "running", screenshot: "abc123" });
    });
    await waitFor(() =>
      expect(screen.getByTestId("stream-frame")).toBeTruthy(),
    );

    act(() => {
      socket.emitStreamMessage({ status: "completed" });
    });

    expect(screen.queryByTestId("stream-frame")).toBeNull();
    expect(screen.getByText("Browser session complete")).toBeTruthy();
  });

  it("sends the stream credential as a subprotocol, never in the URL", async () => {
    render(<BrowserSessionStream browserSessionId="pbs_test" />);

    await waitFor(() => expect(FakeStreamSocket.instances).toHaveLength(1));

    const socket = FakeStreamSocket.instances[0]!;
    expect([...new URL(socket.url).searchParams.keys()]).toEqual(["force_cdp"]);
    expect(socket.protocols).toEqual(["skyvern.v1", "apikey.test"]);
  });

  it("opens no message socket until the user takes control", async () => {
    render(<BrowserSessionStream browserSessionId="pbs_test" />);

    await waitFor(() => expect(FakeStreamSocket.instances).toHaveLength(1));

    expect(FakeStreamSocket.instances[0]?.url).toContain(
      "/stream/browser_sessions/",
    );
    expect(
      FakeStreamSocket.instances.some((socket) =>
        socket.url.includes("/stream/messages/browser_session/"),
      ),
    ).toBe(false);
    expect(cdpInputState).toMatchObject({
      clipboardPasteEnabled: false,
      clipboardCopyEnabled: false,
    });
  });

  it("opens the message channel while the user is in control and pastes over the input socket", async () => {
    vi.useFakeTimers();
    const view = render(
      <BrowserSessionStream browserSessionId="pbs_test" showControlButtons />,
    );
    try {
      await act(async () => Promise.resolve());
      expect(messageSockets("pbs_test")).toHaveLength(0);

      const inputSocket = FakeStreamSocket.instances.find((socket) =>
        socket.url.includes("/stream/cdp_input/browser_session/pbs_test"),
      )!;
      // A server that predates input-socket clipboard gets the paste over the message channel.
      act(() => {
        inputSocket.emit("message", {
          data: JSON.stringify({ kind: "ready" }),
        });
      });
      act(() => cdpInputState.setUserIsControlling?.(true));
      await act(async () => Promise.resolve());
      expect(messageSockets("pbs_test")).toHaveLength(1);
      const first = messageSockets("pbs_test")[0]!;
      act(() => first.emit("open", new Event("open")));

      act(() => cdpInputState.onClipboardPaste?.("old"));
      expect(sentMessages(first)).toContainEqual({
        kind: "clipboard-paste",
        text: "old",
      });

      act(() => {
        inputSocket.emit("message", {
          data: JSON.stringify({ kind: "ready", clipboard: true }),
        });
      });
      act(() => cdpInputState.onClipboardPaste?.("hello"));
      expect(sentMessages(inputSocket)).toContainEqual({
        type: "insertText",
        text: "hello",
      });
      expect(sentMessages(first)).not.toContainEqual({
        kind: "clipboard-paste",
        text: "hello",
      });

      // A drop while in control reconnects instead of leaving paste dead.
      act(() => first.emit("close", new CloseEvent("close", { code: 1006 })));
      await act(async () => vi.advanceTimersByTimeAsync(1000));
      await act(async () => Promise.resolve());
      expect(messageSockets("pbs_test")).toHaveLength(2);
      const second = messageSockets("pbs_test")[1]!;
      act(() => second.emit("open", new Event("open")));

      act(() => cdpInputState.setUserIsControlling?.(false));
      await act(async () => Promise.resolve());
      expect(second.close).toHaveBeenCalled();
      await act(async () => vi.advanceTimersByTimeAsync(1000));
      expect(messageSockets("pbs_test")).toHaveLength(2);
    } finally {
      view.unmount();
      vi.useRealTimers();
    }
  });

  it("holds control only while recording and retakes it after the stream is hidden", async () => {
    const navigateDemonstration = vi.fn();
    useRecordingLauncherStore.setState({
      demonstrationBrowserSessionId: "pbs_test",
      demonstrationRecordingBrowserSessionId: "pbs_test",
      navigateDemonstration,
    });
    const view = render(
      <BrowserSessionStream
        browserSessionId="pbs_test"
        showControlButtons={true}
        enableUrlInput={true}
      />,
    );
    await waitFor(() =>
      expect(FakeStreamSocket.instances.length).toBeGreaterThan(0),
    );
    const streamSocket = FakeStreamSocket.instances.find((socket) =>
      socket.url.includes("/stream/browser_sessions/pbs_test"),
    );
    act(() => {
      streamSocket?.emitStreamMessage({
        status: "running",
        screenshot: "frame",
        url: "https://current.example/",
      });
    });
    await waitFor(() =>
      expect(screen.getByTestId("stream-frame")).toBeTruthy(),
    );

    expect(interactiveStreamState.showControlButtons).toBe(false);
    expect(interactiveStreamState.onHistoryNavigate).toBeUndefined();
    act(() => interactiveStreamState.onNavigate?.("next.example"));
    expect(navigateDemonstration).toHaveBeenCalledWith("next.example");
    const inputSocket = FakeStreamSocket.instances.find((socket) =>
      socket.url.includes("/stream/cdp_input/browser_session/pbs_test"),
    );
    act(() => {
      inputSocket?.emit("message", {
        data: JSON.stringify({ kind: "ready" }),
      });
    });
    await waitFor(() =>
      expect(inputSocket?.send).toHaveBeenCalledWith(
        JSON.stringify({ kind: "take-control" }),
      ),
    );

    view.rerender(
      <BrowserSessionStream
        browserSessionId="pbs_test"
        showControlButtons={false}
        enableUrlInput={true}
      />,
    );
    await waitFor(() => expect(inputSocket?.close).toHaveBeenCalled());

    view.rerender(
      <BrowserSessionStream
        browserSessionId="pbs_test"
        showControlButtons={true}
        enableUrlInput={true}
      />,
    );
    await waitFor(() =>
      expect(
        FakeStreamSocket.instances.filter((socket) =>
          socket.url.includes("/stream/cdp_input/browser_session/pbs_test"),
        ),
      ).toHaveLength(2),
    );
    const reconnectedInputSocket = FakeStreamSocket.instances.filter((socket) =>
      socket.url.includes("/stream/cdp_input/browser_session/pbs_test"),
    )[1];
    act(() => {
      reconnectedInputSocket?.emit("message", {
        data: JSON.stringify({ kind: "ready" }),
      });
    });
    await waitFor(() =>
      expect(reconnectedInputSocket?.send).toHaveBeenCalledWith(
        JSON.stringify({ kind: "take-control" }),
      ),
    );

    act(() =>
      useRecordingLauncherStore.setState({
        demonstrationRecordingBrowserSessionId: null,
      }),
    );
    await waitFor(() =>
      expect(reconnectedInputSocket?.send).toHaveBeenCalledWith(
        JSON.stringify({ kind: "cede-control" }),
      ),
    );
    view.unmount();
  });

  it("shows the terminal panel even if a terminal status arrives with a frame", async () => {
    render(<BrowserSessionStream browserSessionId="pbs_test" />);

    await waitFor(() => expect(FakeStreamSocket.instances).toHaveLength(1));

    act(() => {
      FakeStreamSocket.instances[0]!.emitStreamMessage({
        status: "completed",
        screenshot: "abc123",
      });
    });

    await act(async () => new Promise((resolve) => setTimeout(resolve, 0)));

    expect(screen.queryByTestId("stream-frame")).toBeNull();
    expect(screen.getByText("Browser session complete")).toBeTruthy();
  });

  it("retires the prior socket when the displayed browser session changes", async () => {
    const { rerender } = render(
      <BrowserSessionStream browserSessionId="pbs_first" />,
    );

    await waitFor(() => expect(FakeStreamSocket.instances).toHaveLength(1));
    const firstSocket = FakeStreamSocket.instances[0]!;

    rerender(<BrowserSessionStream browserSessionId="pbs_second" />);
    await waitFor(() => expect(FakeStreamSocket.instances).toHaveLength(2));
    const secondSocket = FakeStreamSocket.instances[1]!;

    // The first socket can report its close after the second socket has already
    // become current. That stale callback must not orphan the second socket.
    act(() => {
      firstSocket.emit("close", { code: 1000, reason: "" });
    });

    rerender(<BrowserSessionStream browserSessionId="pbs_third" />);
    await waitFor(() => expect(FakeStreamSocket.instances).toHaveLength(3));
    const thirdSocket = FakeStreamSocket.instances[2]!;

    expect(secondSocket.close).toHaveBeenCalledOnce();

    act(() => {
      thirdSocket.emitStreamMessage({
        browser_session_id: "pbs_third",
        status: "running",
        screenshot: "third-frame",
      });
      secondSocket.emitStreamMessage({
        browser_session_id: "pbs_second",
        status: "running",
        screenshot: "stale-second-frame",
      });
    });

    await waitFor(() =>
      expect(
        screen.getByTestId("stream-frame").getAttribute("data-frame"),
      ).toBe("third-frame"),
    );
  });

  it("ignores a frame tagged for another browser session", async () => {
    render(<BrowserSessionStream browserSessionId="pbs_current" />);

    await waitFor(() => expect(FakeStreamSocket.instances).toHaveLength(1));
    const socket = FakeStreamSocket.instances[0]!;

    act(() => {
      socket.emitStreamMessage({
        browser_session_id: "pbs_current",
        status: "running",
        screenshot: "current-frame",
      });
      socket.emitStreamMessage({
        browser_session_id: "pbs_other",
        status: "running",
        screenshot: "other-frame",
      });
    });

    await waitFor(() =>
      expect(
        screen.getByTestId("stream-frame").getAttribute("data-frame"),
      ).toBe("current-frame"),
    );
  });

  it("applies a frame's metadata in the same commit as its pixels", async () => {
    render(<BrowserSessionStream browserSessionId="pbs_test" />);
    await waitFor(() => expect(FakeStreamSocket.instances).toHaveLength(1));
    const socket = FakeStreamSocket.instances[0]!;

    act(() => {
      socket.emitStreamMessage({
        status: "running",
        screenshot: "first",
        url: "https://first.test/",
      });
    });
    await waitFor(() =>
      expect(
        screen.getByTestId("stream-frame").getAttribute("data-frame"),
      ).toBe("first"),
    );

    // A navigated frame: its url describes pixels that have not been committed yet,
    // so showing it now would label the previous screenshot with the next page.
    act(() => {
      socket.emitStreamMessage({
        status: "running",
        screenshot: "second",
        url: "https://second.test/",
      });
    });
    const midFlight = screen.getByTestId("stream-frame");
    expect(midFlight.getAttribute("data-frame")).toBe("first");
    expect(midFlight.getAttribute("data-url")).toBe("https://first.test/");

    await waitFor(() =>
      expect(
        screen.getByTestId("stream-frame").getAttribute("data-frame"),
      ).toBe("second"),
    );
    expect(screen.getByTestId("stream-frame").getAttribute("data-url")).toBe(
      "https://second.test/",
    );
  });

  it("does not remap input for metadata-only updates", async () => {
    render(<BrowserSessionStream browserSessionId="pbs_test" />);
    await waitFor(() => expect(FakeStreamSocket.instances).toHaveLength(1));
    const socket = FakeStreamSocket.instances[0]!;

    act(() => {
      socket.emitStreamMessage({
        status: "running",
        screenshot: "first",
        url: "https://first.test/",
        viewport_width: 800,
        viewport_height: 600,
      });
    });
    await waitFor(() =>
      expect(
        screen.getByTestId("stream-frame").getAttribute("data-frame"),
      ).toBe("first"),
    );
    expect(cdpInputState).toMatchObject({
      viewportWidth: 800,
      viewportHeight: 600,
    });

    act(() => {
      socket.emitStreamMessage({
        status: "running",
        url: "https://next.test/",
        viewport_width: 1600,
        viewport_height: 1200,
      });
    });

    expect(screen.getByTestId("stream-frame").getAttribute("data-url")).toBe(
      "https://first.test/",
    );
    expect(cdpInputState).toMatchObject({
      viewportWidth: 800,
      viewportHeight: 600,
    });
  });

  it("coalesces frames that arrive within one animation frame to the latest one", async () => {
    const raf = vi
      .spyOn(window, "requestAnimationFrame")
      .mockImplementation((cb) => {
        setTimeout(() => cb(performance.now()), 0);
        return 1;
      });
    render(<BrowserSessionStream browserSessionId="pbs_test" />);
    await waitFor(() => expect(FakeStreamSocket.instances).toHaveLength(1));
    const socket = FakeStreamSocket.instances[0]!;
    act(() => {
      socket.emitStreamMessage({
        status: "running",
        screenshot: "AAA",
        format: "jpeg",
      });
      socket.emitStreamMessage({
        status: "running",
        screenshot: "BBB",
        format: "jpeg",
      });
    });
    await waitFor(() =>
      expect(
        screen.getByTestId("stream-frame").getAttribute("data-frame"),
      ).toBe("BBB"),
    );
    expect(raf).toHaveBeenCalledTimes(1);
    raf.mockRestore();
  });

  it("mounts the console without remounting the stream view and toggles/focuses it on F12", async () => {
    render(
      <BrowserSessionStream
        browserSessionId="pbs_console"
        interactive
        showControlButtons
        showConsole
      />,
    );
    await waitFor(() =>
      expect(
        FakeStreamSocket.instances.some((s) =>
          s.url.includes("/stream/cdp_input/browser_session/pbs_console"),
        ),
      ).toBe(true),
    );
    const streamSocket = FakeStreamSocket.instances.find((s) =>
      s.url.includes("/stream/browser_sessions/pbs_console"),
    )!;
    const inputSocket = FakeStreamSocket.instances.find((s) =>
      s.url.includes("/stream/cdp_input/browser_session/pbs_console"),
    )!;

    act(() => {
      streamSocket.emitStreamMessage({
        status: "running",
        screenshot: "frame-1",
      });
    });
    const frameBefore = await screen.findByTestId("stream-frame");

    act(() => {
      inputSocket.emit("message", {
        data: JSON.stringify({ kind: "ready" }),
      });
      inputSocket.emit("message", {
        data: JSON.stringify({ kind: "console", available: true }),
      });
    });

    expect(screen.getByRole("button", { name: /console/i })).toBeTruthy();
    expect(screen.getByTestId("stream-frame")).toBe(frameBefore);

    act(() => cdpInputState.setUserIsControlling?.(true));
    const streamContainer = frameBefore.parentElement!;
    act(() => {
      streamContainer.dispatchEvent(
        new KeyboardEvent("keydown", {
          key: "F12",
          code: "F12",
          bubbles: true,
        }),
      );
    });

    const textarea = await screen.findByLabelText(
      "JavaScript to run in the page",
    );
    expect(document.activeElement).toBe(textarea);

    act(() => {
      textarea.dispatchEvent(
        new KeyboardEvent("keydown", {
          key: "F12",
          code: "F12",
          bubbles: true,
        }),
      );
    });

    expect(screen.queryByLabelText("JavaScript to run in the page")).toBeNull();
    expect(document.activeElement).toBe(streamContainer);
  });
});

describe("BrowserSessionStream reconnect lifecycle", () => {
  beforeEach(() => {
    stubAnimationFrame();
    FakeStreamSocket.instances.length = 0;
    vi.clearAllMocks();
    useSettingsStore.getState().setIsUsingABrowser(false);
    useSettingsStore.getState().setBrowserSessionId(null);
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it("reconnects after a real transport disconnect", async () => {
    const server = new DisconnectingWebSocketServer();
    const port = await server.start();
    env.wssBaseUrl = `ws://127.0.0.1:${port}/api/v1`;
    vi.stubGlobal("WebSocket", TransportWebSocket);

    const view = render(
      <BrowserSessionStream browserSessionId="pbs_disconnect" />,
    );
    try {
      await server.waitForConnections(1);
      server.disconnectLatest();
      await server.waitForConnections(2);
    } finally {
      view.unmount();
      await server.stop();
    }
  });

  it("resets the retry budget on a frame and stops at the exhaustion boundary", async () => {
    vi.useFakeTimers();
    vi.stubGlobal("WebSocket", FakeStreamSocket);
    const onStreamStateChange = vi.fn();
    render(
      <BrowserSessionStream
        browserSessionId="pbs_budget"
        onStreamStateChange={onStreamStateChange}
      />,
    );
    await act(async () => Promise.resolve());
    expect(FakeStreamSocket.instances).toHaveLength(1);

    act(() => {
      FakeStreamSocket.instances[FakeStreamSocket.instances.length - 1]!.emit(
        "close",
        {
          code: 1006,
          reason: "",
        },
      );
    });
    await act(async () => vi.advanceTimersByTimeAsync(1000));
    expect(FakeStreamSocket.instances).toHaveLength(2);

    act(() => {
      FakeStreamSocket.instances[
        FakeStreamSocket.instances.length - 1
      ]!.emitStreamMessage({
        status: "running",
        screenshot: "budget-reset-frame",
      });
    });

    for (let attempt = 0; attempt < 20; attempt += 1) {
      act(() => {
        FakeStreamSocket.instances[FakeStreamSocket.instances.length - 1]!.emit(
          "close",
          {
            code: 1006,
            reason: "",
          },
        );
      });
      // Retries back off, so the longest gap covers every attempt in the budget.
      await act(async () =>
        vi.advanceTimersByTimeAsync(STREAM_MAX_RECONNECT_DELAY_MS),
      );
    }
    expect(FakeStreamSocket.instances).toHaveLength(22);
    expect(onStreamStateChange).not.toHaveBeenCalledWith(
      "stopped",
      expect.anything(),
    );

    act(() => {
      FakeStreamSocket.instances[FakeStreamSocket.instances.length - 1]!.emit(
        "close",
        {
          code: 1006,
          reason: "",
        },
      );
    });
    await act(async () =>
      vi.advanceTimersByTimeAsync(STREAM_MAX_RECONNECT_DELAY_MS),
    );
    expect(FakeStreamSocket.instances).toHaveLength(22);
    expect(screen.queryByTestId("stream-frame")).toBeNull();
    expect(screen.getByText("Stream connection dropped")).toBeTruthy();
    expect(onStreamStateChange).toHaveBeenLastCalledWith(
      "stopped",
      "pbs_budget",
    );
  });

  it("reports live on the first frame, connecting through a retried drop, and stopped on a terminal status", async () => {
    vi.useFakeTimers();
    vi.stubGlobal("WebSocket", FakeStreamSocket);
    const onStreamStateChange = vi.fn();
    const reconnecting: boolean[] = [];
    const view = render(
      <BrowserSessionStream
        browserSessionId="pbs_state"
        onStreamStateChange={onStreamStateChange}
        onReconnectingChange={(value) => reconnecting.push(value)}
      />,
    );
    await act(async () => Promise.resolve());

    act(() => {
      FakeStreamSocket.instances[0]!.emit("close", { code: 1006, reason: "" });
    });
    await act(async () => vi.advanceTimersByTimeAsync(1000));
    const socket = FakeStreamSocket.instances[1]!;

    act(() => {
      socket.emitStreamMessage({ status: "running", screenshot: "frame" });
    });
    act(() => {
      vi.advanceTimersToNextFrame();
    });
    expect(onStreamStateChange).toHaveBeenLastCalledWith("live", "pbs_state");

    act(() => {
      socket.emitStreamMessage({ status: "completed" });
      socket.emit("close", { code: 1000, reason: "" });
    });
    expect(onStreamStateChange.mock.calls.map(([state]) => state)).toEqual([
      "connecting",
      "live",
      "stopped",
    ]);
    // A drop before any frame was shown is a first dial, not a reconnect.
    expect(reconnecting).not.toContain(true);

    view.unmount();
    expect(onStreamStateChange).toHaveBeenLastCalledWith("connecting", null);
  });

  it("retires the stale frame when the stream ends non-terminally, and gives the keyboard back to the picture only if nothing else has it (SKY-14617)", async () => {
    vi.useFakeTimers();
    vi.stubGlobal("WebSocket", FakeStreamSocket);
    // jsdom calls a page without a focused element unfocused; a browser does not.
    const pageHasFocus = vi.spyOn(document, "hasFocus").mockReturnValue(true);
    const reconnecting: boolean[] = [];
    render(
      <>
        <BrowserSessionStream
          browserSessionId="pbs_stale"
          showControlButtons
          onReconnectingChange={(value) => reconnecting.push(value)}
        />
        <button type="button">elsewhere</button>
      </>,
    );
    await act(async () => Promise.resolve());
    const elsewhere = screen.getByRole("button", { name: "elsewhere" });
    const showFrame = () => {
      const socket = socketsAt(SCREENCAST_PATH).pop()!;
      act(() => {
        socket.emitStreamMessage({
          status: "running",
          screenshot: "last-live-frame",
        });
      });
      act(() => {
        vi.advanceTimersToNextFrame();
      });
      return screen.getByTestId("stream-frame").parentElement;
    };
    // What the backend sends once its screencast loop returns for a session that is
    // still alive: a bare, non-terminal status, then a clean close.
    const endStream = async () => {
      const socket = socketsAt(SCREENCAST_PATH).pop()!;
      act(() => {
        socket.emitStreamMessage({ status: "running" });
      });
      expect(screen.queryByTestId("stream-frame")).toBeNull();
      expect(
        screen.getByText("This live view has stopped updating"),
      ).toBeTruthy();
      act(() => {
        socket.emit("close", { code: 1000, reason: "" });
      });
      await act(async () => vi.advanceTimersByTimeAsync(1000));
    };

    const inputSocket = () => socketsAt("/stream/cdp_input/").pop()!;
    const firstView = showFrame();
    act(() => inputSocket().emitStreamMessage({ kind: "ready" }));
    act(() => cdpInputState.setUserIsControlling?.(true));
    expect(document.activeElement).toBe(firstView);

    screen.getByRole("button", { name: "stop controlling" }).focus();
    act(() => inputSocket().emit("close", { code: 1012, reason: "" }));
    expect(document.activeElement).toBe(document.body);
    await act(async () => vi.advanceTimersByTimeAsync(1000));
    act(() => inputSocket().emitStreamMessage({ kind: "ready" }));
    expect(document.activeElement).toBe(firstView);

    expect(reconnecting[reconnecting.length - 1]).toBe(false);
    await endStream();
    expect(socketsAt(SCREENCAST_PATH)).toHaveLength(2);
    // Redialling a connection that had shown frames, with none on screen.
    expect(reconnecting[reconnecting.length - 1]).toBe(true);
    const secondView = showFrame();
    expect(reconnecting[reconnecting.length - 1]).toBe(false);
    expect(secondView).not.toBe(firstView);
    expect(document.activeElement).toBe(secondView);

    await endStream();
    pageHasFocus.mockReturnValue(false);
    showFrame();
    expect(document.activeElement).toBe(document.body);

    await endStream();
    pageHasFocus.mockReturnValue(true);
    elsewhere.focus();
    showFrame();
    expect(document.activeElement).toBe(elsewhere);
    pageHasFocus.mockRestore();
  });

  it("terminal status closes once, clears the frame and store, and never retries", async () => {
    vi.useFakeTimers();
    vi.stubGlobal("WebSocket", FakeStreamSocket);
    render(<BrowserSessionStream browserSessionId="pbs_terminal" />);
    await act(async () => Promise.resolve());
    const socket = FakeStreamSocket.instances[0]!;

    act(() => {
      socket.emitStreamMessage({
        status: "running",
        screenshot: "last-live-frame",
      });
    });
    act(() => {
      vi.advanceTimersToNextFrame();
    });
    expect(useSettingsStore.getState()).toMatchObject({
      isUsingABrowser: true,
      browserSessionId: "pbs_terminal",
    });

    act(() => {
      socket.emitStreamMessage({ status: "completed" });
      socket.emit("close", { code: 1006, reason: "" });
    });
    await act(async () => vi.advanceTimersByTimeAsync(1000));

    expect(socket.close).toHaveBeenCalledOnce();
    expect(FakeStreamSocket.instances).toHaveLength(1);
    expect(screen.queryByTestId("stream-frame")).toBeNull();
    expect(useSettingsStore.getState()).toMatchObject({
      isUsingABrowser: false,
      browserSessionId: null,
    });
  });

  it("unmount closes the stream and cancels any retry", async () => {
    vi.useFakeTimers();
    vi.stubGlobal("WebSocket", FakeStreamSocket);
    const view = render(
      <BrowserSessionStream browserSessionId="pbs_unmount" />,
    );
    await act(async () => Promise.resolve());
    const socket = FakeStreamSocket.instances[0]!;

    view.unmount();
    act(() => {
      socket.emit("close", { code: 1006, reason: "" });
    });
    await act(async () => vi.advanceTimersByTimeAsync(1000));

    expect(socket.close).toHaveBeenCalledOnce();
    expect(FakeStreamSocket.instances).toHaveLength(1);
  });

  it("retries without a credential, but never after a rejected one", async () => {
    vi.useFakeTimers();
    vi.stubGlobal("WebSocket", FakeStreamSocket);
    render(<BrowserSessionStream browserSessionId="pbs_no_credential" />);
    await act(async () => Promise.resolve());
    const first = FakeStreamSocket.instances[0]!;
    act(() => {
      first.emitStreamMessage({ status: "running", screenshot: "frame" });
    });
    act(() => {
      vi.advanceTimersToNextFrame();
    });

    vi.mocked(getWebSocketProtocols)
      .mockResolvedValueOnce(["skyvern.v1"])
      .mockRejectedValueOnce(new Error("offline"));
    act(() => first.emit("close", { code: 1012, reason: "" }));
    await act(async () => vi.advanceTimersByTimeAsync(3000));
    expect(FakeStreamSocket.instances).toHaveLength(1);
    await act(async () => vi.advanceTimersByTimeAsync(4000));
    expect(FakeStreamSocket.instances).toHaveLength(2);
    expect(screen.getByTestId("stream-frame")).toBeTruthy();

    act(() => {
      const socket = FakeStreamSocket.instances[1]!;
      socket.emit("message", { data: "Invalid credential provided" });
      socket.emit("close", { code: 1000, reason: "" });
    });
    await act(async () => vi.advanceTimersByTimeAsync(1000));

    expect(FakeStreamSocket.instances).toHaveLength(2);
    expect(screen.queryByTestId("stream-frame")).toBeNull();
  });
});

describe("shouldReconnectStream", () => {
  it("reconnects a stream that closed before it finished (SKY-14617)", () => {
    expect(
      shouldReconnectStream({
        streamFinished: false,
        reconnectAttempts: 0,
      }),
    ).toBe(true);
  });

  it("does not reconnect a finished or exhausted stream", () => {
    expect(
      shouldReconnectStream({
        streamFinished: true,
        reconnectAttempts: 0,
      }),
    ).toBe(false);
    expect(
      shouldReconnectStream({
        streamFinished: false,
        reconnectAttempts: 20,
      }),
    ).toBe(false);
  });
});
