// @vitest-environment jsdom

import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { type ComponentProps, useEffect } from "react";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

import {
  FakeStreamSocket,
  SCREENCAST_PATH,
  socketsAt,
  stubAnimationFrame,
} from "@/testUtils/fakeStreamSocket";
import { RunLiveStream } from "./RunLiveStream";

let external = false;
const realSessionStream = vi.hoisted(() => ({ enabled: false }));

vi.mock("@/hooks/useExternalBrowserSession", () => ({
  useExternalBrowserSession: () => ({
    isExternal: external,
    isLookupPending: false,
  }),
}));

vi.mock(
  "@/routes/browserSessions/BrowserSessionStream",
  async (importOriginal) => {
    const actual =
      await importOriginal<
        typeof import("@/routes/browserSessions/BrowserSessionStream")
      >();
    type Props = ComponentProps<typeof actual.BrowserSessionStream>;
    const StubSessionStream = ({ onStreamStateChange }: Props) => {
      useEffect(() => {
        onStreamStateChange?.("live", "pbs_1");
      }, [onStreamStateChange]);
      return <div data-testid="session-stream" />;
    };
    return {
      BrowserSessionStream: (props: Props) =>
        realSessionStream.enabled ? (
          <actual.BrowserSessionStream {...props} />
        ) : (
          <StubSessionStream {...props} />
        ),
    };
  },
);

vi.mock("../../workflowRun/WorkflowRunStream", () => ({
  WorkflowRunStream: () => <div data-testid="run-stream" />,
}));

vi.mock("@/util/env", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/util/env")>()),
  newWssBaseUrl: "ws://127.0.0.1:8000/api/v1",
  getWebSocketProtocols: async () => ["skyvern.v1", "apikey.test"],
}));

vi.mock("@/hooks/useCredentialGetter", () => {
  const credentialGetter = async () => null;
  return { useCredentialGetter: () => credentialGetter };
});

afterEach(() => {
  cleanup();
  external = false;
});

describe("RunLiveStream", () => {
  test("streams the session, not the per-run key, for a session-backed run", () => {
    render(
      <RunLiveStream
        workflowRunId="wr_1"
        browserSessionId="pbs_1"
        interactive={false}
      />,
    );
    expect(screen.queryByTestId("session-stream")).not.toBeNull();
    expect(screen.queryByTestId("run-stream")).toBeNull();
  });

  test("mounts no stream for a registered external browser", () => {
    external = true;
    const onStreamStateChange = vi.fn();
    render(
      <RunLiveStream
        workflowRunId="wr_1"
        browserSessionId="pbs_ext"
        interactive={false}
        onStreamStateChange={onStreamStateChange}
      />,
    );
    expect(onStreamStateChange).toHaveBeenLastCalledWith("stopped", "pbs_ext");
    expect(
      screen.getByText(
        "Live view is not available for a registered external browser.",
      ),
    ).not.toBeNull();
    expect(screen.queryByTestId("session-stream")).toBeNull();
    expect(screen.queryByTestId("run-stream")).toBeNull();
  });

  test("streams the per-run key when the run has no browser session", () => {
    render(
      <RunLiveStream
        workflowRunId="wr_1"
        browserSessionId={null}
        interactive={false}
      />,
    );
    expect(screen.queryByTestId("run-stream")).not.toBeNull();
  });
});

test("shows retry waits through the theme-aware status panel", () => {
  render(
    <RunLiveStream
      workflowRunId="wr_wait"
      run={{
        workflow_run_id: "wr_wait",
        status: "failed",
        retry_pending: true,
      }}
      browserSessionId={null}
      interactive={false}
    />,
  );
  const panel = screen.getByRole("status");
  expect(panel.textContent).toContain("Retry pending");
  expect(panel.textContent).toContain(
    "The live view reconnects when the next attempt starts.",
  );
  expect(panel.className).toContain("bg-white");
  expect(panel.className).toContain("text-neutral-600");
  expect(screen.queryByTestId("run-stream")).toBeNull();
});

describe("RunLiveStream through the real session stream", () => {
  const SESSION = "pbs_session";

  class NoopResizeObserver {
    observe() {}
    unobserve() {}
    disconnect() {}
  }

  function renderStream() {
    return render(
      <RunLiveStream
        workflowRunId="wr_1"
        browserSessionId={SESSION}
        interactive={false}
      />,
    );
  }

  beforeEach(() => {
    realSessionStream.enabled = true;
    stubAnimationFrame();
    vi.stubGlobal("WebSocket", FakeStreamSocket);
    vi.stubGlobal("ResizeObserver", NoopResizeObserver);
  });

  afterEach(() => {
    cleanup();
    realSessionStream.enabled = false;
    FakeStreamSocket.instances.length = 0;
    vi.unstubAllGlobals();
  });

  test("opens the session's screencast", async () => {
    renderStream();
    await waitFor(() => expect(socketsAt(SCREENCAST_PATH)).toHaveLength(1));
    expect(new URL(socketsAt(SCREENCAST_PATH)[0]!.url).pathname).toBe(
      `/api/v1/stream/browser_sessions/${SESSION}`,
    );
  });
});
