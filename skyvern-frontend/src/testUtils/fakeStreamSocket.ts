import { vi } from "vitest";

class FakeStreamSocket {
  static readonly OPEN = 1;
  static instances: FakeStreamSocket[] = [];

  readonly readyState = FakeStreamSocket.OPEN;
  readonly send = vi.fn();
  close = vi.fn();
  readonly url: string;
  readonly protocols: string | string[] | undefined;
  onopen: ((event: Event) => void) | null = null;
  onmessage: ((event: MessageEvent) => void) | null = null;
  onclose: ((event: CloseEvent) => void) | null = null;

  private listeners: Record<string, Array<(event: unknown) => void>> = {};

  constructor(url: string, protocols?: string | string[]) {
    this.url = url;
    this.protocols = protocols;
    FakeStreamSocket.instances.push(this);
  }

  addEventListener(type: string, listener: (event: unknown) => void) {
    this.listeners[type] = [...(this.listeners[type] ?? []), listener];
  }

  removeEventListener() {}

  emit(type: string, event: unknown) {
    if (type === "open") {
      this.onopen?.(event as Event);
    } else if (type === "message") {
      this.onmessage?.(event as MessageEvent);
    } else if (type === "close") {
      this.onclose?.(event as CloseEvent);
    }
    for (const listener of this.listeners[type] ?? []) {
      listener(event);
    }
  }

  emitStreamMessage(message: Record<string, unknown>) {
    this.emit("message", { data: JSON.stringify(message) });
  }
}

function socketsAt(path: string): FakeStreamSocket[] {
  return FakeStreamSocket.instances.filter((socket) =>
    new URL(socket.url).pathname.includes(path),
  );
}

const SCREENCAST_PATH = "/stream/browser_sessions/";

function stubAnimationFrame(): void {
  vi.stubGlobal(
    "requestAnimationFrame",
    vi.fn((callback: FrameRequestCallback) =>
      window.setTimeout(() => callback(performance.now()), 0),
    ),
  );
  vi.stubGlobal(
    "cancelAnimationFrame",
    vi.fn((handle: number) => window.clearTimeout(handle)),
  );
}

export { FakeStreamSocket, SCREENCAST_PATH, socketsAt, stubAnimationFrame };
