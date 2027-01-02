// @vitest-environment jsdom

import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

import { ActionTypes, Status, type ActionsApiResponse } from "@/api/types";
import type { StreamStateChangeHandler } from "@/routes/streaming/streamState";
import { TooltipProvider } from "@/components/ui/tooltip";
import { useSettingsStore } from "@/store/SettingsStore";
import { useRunViewStore } from "@/store/RunViewStore";
import { useStudioBrowserStore } from "@/store/useStudioBrowserStore";

import type {
  WorkflowRunBlock,
  WorkflowRunTimelineItem,
} from "../types/workflowRunTypes";
import { BrowserPaneActions, BrowserPaneViewPills } from "./BrowserPaneHeader";
import { BrowserTab } from "./BrowserTab";
import { StudioShellContext } from "./StudioShellContext";

const mocks = vi.hoisted(() => ({
  workflowRun: undefined as unknown,
  timeline: undefined as unknown,
  debugSession: undefined as unknown,
  runs: [] as Array<{ workflow_run_id: string }>,
  realScreenshot: false,
  artifactsByUrl: {} as Record<
    string,
    Array<Record<string, unknown>> | Record<string, unknown>
  >,
  sessionsByUrl: {} as Record<
    string,
    { browser_session_id: string; completed_at: string | null }
  >,
  streamExternal: false,
}));

vi.mock("@/api/AxiosClient", () => ({
  getClient: async () => ({
    get: async (url: string) => ({
      data:
        Object.entries(mocks.sessionsByUrl).find(([path]) =>
          url.includes(path),
        )?.[1] ??
        Object.entries(mocks.artifactsByUrl).find(([path]) =>
          url.includes(path),
        )?.[1] ??
        [],
    }),
  }),
}));

vi.mock("../hooks/useWorkflowRunWithWorkflowQuery", () => ({
  useWorkflowRunWithWorkflowQuery: (options?: { workflowRunId?: string }) => ({
    data: options?.workflowRunId ? mocks.workflowRun : undefined,
  }),
}));
vi.mock("../hooks/useWorkflowRunTimelineQuery", () => ({
  useWorkflowRunTimelineQuery: (options?: { workflowRunId?: string }) => ({
    data: options?.workflowRunId ? mocks.timeline : undefined,
  }),
}));
vi.mock("../hooks/useDebugSessionQuery", () => ({
  useDebugSessionQuery: () => ({ data: mocks.debugSession }),
}));
vi.mock("../hooks/useWorkflowRunsQuery", () => ({
  useWorkflowRunsQuery: () => ({ data: mocks.runs, isPending: false }),
}));
vi.mock("@/hooks/useExternalBrowserSession", () => ({
  useExternalBrowserSession: () => ({
    isExternal: mocks.streamExternal,
    isLookupPending: false,
  }),
}));
vi.mock("posthog-js/react", () => ({
  usePostHog: () => ({ capture: vi.fn() }),
}));
vi.mock("@/hooks/useCredentialGetter", () => ({
  useCredentialGetter: () => null,
}));
vi.mock("@/routes/streaming/StreamDiagnostics", () => ({
  EXTERNAL_BROWSER_DIAGNOSTIC: { title: "external" },
  StreamStatusPanel: ({
    diagnostic,
  }: {
    diagnostic: { title: string; detail?: string };
  }) => (
    <div data-testid="stream-status">
      <span>{diagnostic.title}</span>
      <span>{diagnostic.detail}</span>
    </div>
  ),
}));
vi.mock("./runview/HeroRecording", () => ({
  HeroRecording: ({ recordingUrls }: { recordingUrls: string[] }) => (
    <div data-testid="hero-recording" data-count={recordingUrls.length} />
  ),
}));
vi.mock("./runview/HeroScreenshot", async (importOriginal) => {
  const actual =
    await importOriginal<typeof import("./runview/HeroScreenshot")>();
  return {
    HeroScreenshot: (props: Parameters<typeof actual.HeroScreenshot>[0]) =>
      mocks.realScreenshot ? (
        <actual.HeroScreenshot {...props} />
      ) : (
        <div
          data-testid="hero-screenshot"
          data-selection={JSON.stringify(props.selection)}
        />
      ),
  };
});
vi.mock("./runview/RunLiveStream", () => ({
  RunLiveStream: (props: {
    workflowRunId: string;
    browserSessionId: string | null;
    interactive: boolean;
    onStreamStateChange?: StreamStateChangeHandler;
  }) => (
    <div
      data-testid="run-live-stream"
      data-run={props.workflowRunId}
      data-session={props.browserSessionId ?? ""}
      data-interactive={props.interactive ? "yes" : "no"}
    >
      {(["live", "stopped"] as const).map((state) => (
        <button
          key={state}
          type="button"
          onClick={() =>
            props.onStreamStateChange?.(state, props.browserSessionId)
          }
        >
          emit run {state}
        </button>
      ))}
    </div>
  ),
}));
const initialBrowserState = useStudioBrowserStore.getState();
const initialRunViewState = useRunViewStore.getState();
const initialSettingsState = useSettingsStore.getState();

function buildBlock(
  overrides: Partial<WorkflowRunBlock> = {},
): WorkflowRunBlock {
  return {
    workflow_run_block_id: "wrb_1",
    workflow_run_id: "wr_1",
    parent_workflow_run_block_id: null,
    block_type: "computer_use",
    label: "Go to portal",
    description: null,
    title: null,
    status: Status.Completed,
    failure_reason: null,
    output: null,
    continue_on_failure: false,
    task_id: null,
    url: null,
    navigation_goal: null,
    navigation_payload: null,
    data_extraction_goal: null,
    data_schema: null,
    terminate_criterion: null,
    complete_criterion: null,
    include_action_history_in_verification: null,
    engine: null,
    actions: null,
    created_at: "2026-01-01T00:00:00Z",
    modified_at: "2026-01-01T00:00:00Z",
    duration: null,
    loop_values: null,
    current_value: null,
    current_index: null,
    ...overrides,
  };
}

function buildAction(
  overrides: Partial<ActionsApiResponse> = {},
): ActionsApiResponse {
  return {
    action_id: "act_1",
    action_type: ActionTypes.Click,
    status: Status.Completed,
    intention: "Click the login button",
    description: null,
    reasoning: null,
    step_id: "step_1",
    action_order: 0,
    screenshot_artifact_id: "art_1",
    ...overrides,
  } as ActionsApiResponse;
}

function buildBlockItem(
  block: WorkflowRunBlock,
  children: Array<WorkflowRunTimelineItem> = [],
): WorkflowRunTimelineItem {
  return {
    type: "block",
    block,
    children,
    thought: null,
    created_at: block.created_at,
    modified_at: block.modified_at,
  };
}

function seedRun({
  status,
  browserSessionId = null,
  recordingUrl = null,
}: {
  status: Status;
  browserSessionId?: string | null;
  recordingUrl?: string | null;
}) {
  mocks.runs = [{ workflow_run_id: "wr_1" }];
  mocks.workflowRun = {
    workflow_run_id: "wr_1",
    status,
    created_at: "2026-09-24T12:00:00",
    browser_session_id: browserSessionId,
    recording_url: recordingUrl,
    recording_urls: recordingUrl ? [recordingUrl] : null,
    workflow: {
      workflow_definition: { blocks: [], finally_block_label: null },
    },
  };
  mocks.timeline = [buildBlockItem(buildBlock({ actions: [buildAction()] }))];
}

function renderBrowserPane(initialPath: string) {
  const setBrowserStreamSlot = vi.fn();
  const queryClient = new QueryClient();
  const pane = () => (
    <QueryClientProvider client={queryClient}>
      <TooltipProvider delayDuration={0}>
        <StudioShellContext.Provider
          value={{
            emberPortalEl: null,
            setEditorStreamSlot: () => {},
            setBrowserStreamSlot,
            setRunStreamSlot: () => {},
          }}
        >
          <MemoryRouter initialEntries={[initialPath]}>
            <Routes>
              <Route
                path="/workflows/:workflowPermanentId/studio"
                element={
                  <>
                    <div data-testid="pane-header">
                      <BrowserPaneViewPills />
                      <BrowserPaneActions />
                    </div>
                    <BrowserTab />
                    <LocationProbe />
                  </>
                }
              />
            </Routes>
          </MemoryRouter>
        </StudioShellContext.Provider>
      </TooltipProvider>
    </QueryClientProvider>
  );
  const view = render(pane());
  return {
    ...view,
    setBrowserStreamSlot,
    queryClient,
    rerenderPane: () => view.rerender(pane()),
  };
}

function LocationProbe() {
  const location = useLocation();
  return <div data-testid="location-search">{location.search}</div>;
}

const STUDIO_PATH = "/workflows/wpid_test/studio?panes=ember,browser";

function selectBrowserTab(tab: string | HTMLElement) {
  fireEvent.click(
    typeof tab === "string" ? screen.getByRole("tab", { name: tab }) : tab,
  );
}

beforeEach(() => {
  useStudioBrowserStore.setState(initialBrowserState, true);
  useRunViewStore.setState(initialRunViewState, true);
  useSettingsStore.setState(initialSettingsState, true);
  mocks.workflowRun = undefined;
  mocks.timeline = undefined;
  mocks.debugSession = undefined;
  mocks.runs = [];
  mocks.realScreenshot = false;
  mocks.artifactsByUrl = {};
  mocks.sessionsByUrl = {};
  mocks.streamExternal = false;
});

afterEach(() => {
  cleanup();
});

describe("BrowserTab view machine", () => {
  it("keeps the recording view synchronized with the URL", async () => {
    seedRun({
      status: Status.Completed,
      recordingUrl: "https://example.com/recording.webm",
    });
    renderBrowserPane("/workflows/wpid_test/studio?wr=wr_1&view=recording");

    await waitFor(() => {
      expect(
        screen
          .getByRole("tab", { name: "Recording" })
          .getAttribute("aria-selected"),
      ).toBe("true");
    });

    selectBrowserTab("Screenshots");
    await waitFor(() => {
      expect(screen.getByTestId("location-search").textContent).not.toContain(
        "view=recording",
      );
    });

    selectBrowserTab("Recording");
    await waitFor(() => {
      expect(screen.getByTestId("location-search").textContent).toContain(
        "view=recording",
      );
      expect(screen.getByTestId("location-search").textContent).not.toContain(
        "panes=",
      );
    });
  });

  it("keeps a recording deep link pinned when frame hydration updates", async () => {
    seedRun({ status: Status.Failed, recordingUrl: "https://r.test/1.mp4" });
    renderBrowserPane(
      "/workflows/wpid_test/studio?wr=wr_1&active=wrb_1&view=recording",
    );

    await waitFor(() => {
      expect(
        screen
          .getByRole("tab", { name: "Recording" })
          .getAttribute("aria-selected"),
      ).toBe("true");
    });

    act(() => useRunViewStore.getState().pinFrame("wrb_1"));

    await waitFor(() => {
      expect(
        screen
          .getByRole("tab", { name: "Recording" })
          .getAttribute("aria-selected"),
      ).toBe("true");
    });
  });

  it("keeps Live selected during a retry wait and pauses artifact polling until execution resumes", () => {
    mocks.realScreenshot = true;
    seedRun({ status: Status.Running });
    const block = buildBlock({
      actions: [buildAction({ screenshot_artifact_id: null })],
    });
    mocks.timeline = [buildBlockItem(block)];
    const { queryClient, rerenderPane } = renderBrowserPane(
      `${STUDIO_PATH}&wr=wr_1`,
    );
    const expectLive = () =>
      expect(
        screen.getByRole("tab", { name: "Live" }).getAttribute("aria-selected"),
      ).toBe("true");
    const expectArtifactPolling = (interval: number | false) => {
      const queries = queryClient
        .getQueryCache()
        .getAll()
        .filter(
          (query) =>
            query.queryKey[query.queryKey.length - 1] === "artifacts" &&
            query.queryKey[1] != null,
        );
      expect(queries).toHaveLength(1);
      for (const query of queries) {
        expect(query.observers[0]?.options.refetchInterval).toBe(interval);
      }
      expect(
        queries.find((query) => query.queryKey[0] === "step")?.observers[0]
          ?.options.enabled,
      ).toBe(true);
    };

    expectLive();
    mocks.workflowRun = Object.assign({}, mocks.workflowRun, {
      status: Status.Failed,
      retry_pending: true,
    });
    rerenderPane();
    expectLive();
    expect(
      screen.getByText(
        "The live view reconnects when the next attempt starts.",
      ),
    ).toBeTruthy();

    selectBrowserTab("Screenshots");
    expectArtifactPolling(false);
    selectBrowserTab("Live");

    mocks.workflowRun = Object.assign({}, mocks.workflowRun, {
      status: Status.Running,
      retry_pending: false,
      attempt: 2,
    });
    mocks.timeline = [{ ...buildBlockItem(block), attempt: 2 }];
    rerenderPane();
    expectLive();
    expect(screen.getByTestId("run-live-stream")).toBeTruthy();
    selectBrowserTab("Screenshots");
    expectArtifactPolling(5000);
  });

  it("keeps historical screenshots and recordings accessible during a retry wait", async () => {
    seedRun({ status: Status.Completed, recordingUrl: "https://r.test/1.mp4" });
    mocks.artifactsByUrl = {
      "workflow_run_block/wrb_historical/": [
        { artifact_id: "art_h", artifact_type: "screenshot_llm" },
      ],
    };
    mocks.workflowRun = Object.assign({}, mocks.workflowRun, {
      retry_pending: true,
      attempt: 2,
    });
    mocks.timeline = [
      {
        ...buildBlockItem(
          buildBlock({ workflow_run_block_id: "wrb_historical" }),
        ),
        attempt: 1,
      },
    ];
    renderBrowserPane(`${STUDIO_PATH}&wr=wr_1&active=wrb_historical`);

    const retryMessage =
      "The live view reconnects when the next attempt starts.";
    expect(screen.queryByText(retryMessage)).toBeNull();
    expect(
      JSON.parse(
        screen.getByTestId("hero-screenshot").getAttribute("data-selection") ??
          "{}",
      ),
    ).toEqual({
      kind: "block",
      workflowRunBlockId: "wrb_historical",
      blockType: "computer_use",
    });

    selectBrowserTab("Recording");
    expect(screen.getByTestId("hero-recording")).toBeTruthy();
    expect(screen.queryByText(retryMessage)).toBeNull();

    selectBrowserTab(await screen.findByRole("tab", { name: "Screenshots" }));
    expect(screen.getByTestId("hero-screenshot")).toBeTruthy();
    expect(screen.queryByText(retryMessage)).toBeNull();

    selectBrowserTab("Live");
    expect(screen.getByText(retryMessage)).toBeTruthy();
    expect(screen.queryByTestId("run-live-stream")).toBeNull();
  });

  it("shows the live debug stream slot with no run history", () => {
    mocks.debugSession = { browser_session_id: "pbs_test" };
    renderBrowserPane(STUDIO_PATH);

    expect(screen.getByTestId("browser-pane-stream-slot")).toBeTruthy();
    // No run open: Recording/Screenshots would replay nothing, so the whole
    // view switcher is gone rather than disabled.
    expect(screen.queryByRole("tablist", { name: "Browser view" })).toBeNull();
    expect(screen.queryByRole("tab", { name: "Screenshots" })).toBeNull();
  });

  it("never strands a zero-run workflow on the screenshots empty state", () => {
    // A pill intent left over from a run that was open earlier in the session.
    useStudioBrowserStore.setState({ view: "screenshots" });
    renderBrowserPane(STUDIO_PATH);

    expect(screen.queryByText("Waiting for the first action")).toBeNull();
    expect(screen.getByTestId("stream-status").textContent).toContain(
      "Warming up your browser",
    );
  });

  it("leaves the inspected run's id out of the Browser header", () => {
    seedRun({ status: Status.Completed });
    renderBrowserPane(`${STUDIO_PATH}&wr=wr_1`);

    expect(screen.queryByTestId("browser-pane-run-cue")).toBeNull();
    expect(screen.getByRole("tab", { name: "Screenshots" })).toBeTruthy();
  });

  it("selects each view from the Browser header's tabs", () => {
    seedRun({ status: Status.Completed, recordingUrl: "https://r.test/1.mp4" });
    mocks.debugSession = { browser_session_id: "pbs_test" };
    renderBrowserPane(`${STUDIO_PATH}&wr=wr_1`);

    for (const name of ["Screenshots", "Recording", "Screenshots"]) {
      selectBrowserTab(name);
      expect(
        screen.getByRole("tab", { name }).getAttribute("aria-selected"),
      ).toBe("true");
    }
  });

  it("registers the shell stream slot while live", () => {
    mocks.debugSession = { browser_session_id: "pbs_test" };
    const { setBrowserStreamSlot } = renderBrowserPane(STUDIO_PATH);

    expect(setBrowserStreamSlot).toHaveBeenCalledWith(expect.any(HTMLElement));
  });

  it("shows the warming panel with no session and no history", () => {
    renderBrowserPane(STUDIO_PATH);

    expect(screen.getByTestId("stream-status").textContent).toContain(
      "Warming up your browser",
    );
  });

  it("edit entry stays on the (booting) live surface, not the latest run's replay", () => {
    // The latest run has a recording but the URL names no run: the pane must
    // come up live (warming) instead of flashing the replay while the debug
    // session boots.
    seedRun({ status: Status.Completed, recordingUrl: "https://r.test/1.mp4" });
    renderBrowserPane(STUDIO_PATH);

    expect(screen.queryByTestId("hero-recording")).toBeNull();
    expect(screen.getByTestId("stream-status").textContent).toContain(
      "Warming up your browser",
    );
    expect(screen.queryByRole("tab", { name: "Recording" })).toBeNull();
  });

  it("prefers the live debug browser over an old run's replay when idle", () => {
    seedRun({ status: Status.Completed, recordingUrl: "https://r.test/1.mp4" });
    mocks.debugSession = { browser_session_id: "pbs_test" };
    renderBrowserPane(STUDIO_PATH);

    expect(screen.getByTestId("browser-pane-stream-slot")).toBeTruthy();
  });

  it("replays a finished run named in the URL even while the session is live", () => {
    seedRun({ status: Status.Completed, recordingUrl: "https://r.test/1.mp4" });
    mocks.debugSession = { browser_session_id: "pbs_test" };
    renderBrowserPane(`${STUDIO_PATH}&wr=wr_1`);

    expect(screen.getByTestId("hero-recording")).toBeTruthy();
  });

  it("keeps a finished Ember-focused run that ran in the debug session on the live debug browser", () => {
    seedRun({ status: Status.Completed, browserSessionId: "pbs_test" });
    mocks.timeline = [
      buildBlockItem(
        buildBlock({
          actions: [buildAction({ screenshot_artifact_id: null })],
        }),
      ),
    ];
    mocks.debugSession = { browser_session_id: "pbs_test" };
    renderBrowserPane(`${STUDIO_PATH}&wr=wr_1&wrs=ember`);

    expect(screen.getByTestId("browser-pane-stream-slot")).toBeTruthy();
    expect(screen.queryByTestId("hero-recording")).toBeNull();
    expect(screen.queryByTestId("hero-screenshot")).toBeNull();
  });

  it("replays a finished Ember-focused run that ran in its own browser", () => {
    seedRun({
      status: Status.Completed,
      browserSessionId: "pbs_run",
      recordingUrl: "https://r.test/1.mp4",
    });
    mocks.debugSession = { browser_session_id: "pbs_test" };
    renderBrowserPane(`${STUDIO_PATH}&wr=wr_1&wrs=ember`);

    expect(screen.getByTestId("hero-recording")).toBeTruthy();
    expect(screen.queryByTestId("browser-pane-stream-slot")).toBeNull();
  });

  it("shows the debug browser live while Ember works in it over a failed run", () => {
    seedRun({
      status: Status.Failed,
      browserSessionId: "pbs_run",
      recordingUrl: "https://r.test/1.mp4",
    });
    mocks.debugSession = { browser_session_id: "pbs_test" };
    useStudioBrowserStore.setState({ emberTurnActive: true });
    renderBrowserPane(`${STUDIO_PATH}&wr=wr_1&wrs=pbs_test`);

    expect(screen.getByTestId("browser-pane-stream-slot")).toBeTruthy();
    expect(screen.queryByTestId("run-live-stream")).toBeNull();
  });

  it("names Ember's browser while the run it focused is not finished", () => {
    seedRun({ status: Status.Running, browserSessionId: "pbs_run" });
    mocks.debugSession = { browser_session_id: "pbs_test" };
    useStudioBrowserStore.setState({ emberTurnActive: true });
    renderBrowserPane(`${STUDIO_PATH}&wr=wr_1&wrs=pbs_test`);

    expect(screen.getByTestId("browser-pane-stream-slot")).toBeTruthy();
    expect(
      screen
        .getByRole("tab", { name: "Ember browser" })
        .getAttribute("aria-selected"),
    ).toBe("true");
  });

  it.each([
    ["names a browser the studio cannot show", "pbs_other", true],
    ["is left over from a turn that is no longer running", "pbs_test", false],
  ])(
    "keeps the failed run's replay when the Ember pin %s",
    (_case, pinned, turnActive) => {
      seedRun({
        status: Status.Failed,
        browserSessionId: "pbs_run",
        recordingUrl: "https://r.test/1.mp4",
      });
      mocks.debugSession = { browser_session_id: "pbs_test" };
      useStudioBrowserStore.setState({ emberTurnActive: turnActive });
      renderBrowserPane(`${STUDIO_PATH}&wr=wr_1&wrs=${pinned}`);

      expect(screen.getByTestId("hero-screenshot")).toBeTruthy();
      expect(screen.queryByTestId("run-live-stream")).toBeNull();
      expect(screen.queryByTestId("browser-pane-stream-slot")).toBeNull();
    },
  );

  it("streams a finished run's own browser while Ember inspects it there", async () => {
    seedRun({
      status: Status.Failed,
      browserSessionId: "pbs_run",
      recordingUrl: "https://r.test/1.mp4",
    });
    mocks.debugSession = { browser_session_id: "pbs_test" };
    mocks.sessionsByUrl["/browser_sessions/pbs_run"] = {
      browser_session_id: "pbs_run",
      completed_at: null,
    };
    useStudioBrowserStore.setState({ emberTurnActive: true });
    renderBrowserPane(`${STUDIO_PATH}&wr=wr_1&wrs=pbs_run`);

    await waitFor(() =>
      expect(
        screen.getByTestId("run-live-stream").getAttribute("data-session"),
      ).toBe("pbs_run"),
    );
    expect(screen.queryByTestId("browser-pane-stream-slot")).toBeNull();
    expect(
      screen
        .getByRole("tab", { name: "Live browser" })
        .getAttribute("aria-selected"),
    ).toBe("true");
  });

  it("keeps the replay when Ember names a finished run's browser that has closed", async () => {
    seedRun({
      status: Status.Failed,
      browserSessionId: "pbs_run",
      recordingUrl: "https://r.test/1.mp4",
    });
    mocks.debugSession = { browser_session_id: "pbs_test" };
    mocks.sessionsByUrl["/browser_sessions/pbs_run"] = {
      browser_session_id: "pbs_run",
      completed_at: "2026-09-24T12:05:00",
    };
    useStudioBrowserStore.setState({ emberTurnActive: true });
    const { queryClient } = renderBrowserPane(
      `${STUDIO_PATH}&wr=wr_1&wrs=pbs_run`,
    );

    await waitFor(() =>
      expect(
        queryClient.getQueryData(["browserSession", "pbs_run"]),
      ).toBeDefined(),
    );
    expect(screen.getByTestId("hero-screenshot")).toBeTruthy();
    expect(screen.queryByTestId("run-live-stream")).toBeNull();
  });

  it("shows the inspected action, and its screenshot under Browser, when ?active= is set", async () => {
    seedRun({ status: Status.Completed });
    mocks.artifactsByUrl = {
      "/artifacts/art_1": {
        artifact_id: "art_1",
        uri: "https://r.test/1.png",
      },
    };
    mocks.debugSession = { browser_session_id: "pbs_test" };
    renderBrowserPane(`${STUDIO_PATH}&wr=wr_1&wrs=ember&active=act_1`);

    expect(
      screen.getByRole("heading", { name: "Clicked on the page" }),
    ).toBeTruthy();

    selectBrowserTab(await screen.findByRole("tab", { name: "Browser" }));
    const shot = screen.getByTestId("hero-screenshot");
    expect(JSON.parse(shot.getAttribute("data-selection") ?? "{}")).toEqual({
      kind: "action",
      artifactId: "art_1",
      stepId: "step_1",
      actionOrder: 0,
      workflowRunBlockId: null,
    });
  });

  it("gives a failed code block's trailing row its block so the hero can fall back to a block screenshot", async () => {
    mocks.artifactsByUrl = {
      "workflow_run_block/wrb_1/": [
        { artifact_id: "art_block", artifact_type: "screenshot_llm" },
      ],
    };
    seedRun({ status: Status.Failed });
    mocks.timeline = [
      buildBlockItem(
        buildBlock({
          block_type: "code",
          status: Status.Failed,
          actions: [
            buildAction({
              action_id: "act_failed",
              action_type: ActionTypes.NullAction,
              status: Status.Failed,
              action_order: 1,
              screenshot_artifact_id: null,
            }),
            buildAction(),
          ],
        }),
      ),
    ];
    mocks.debugSession = { browser_session_id: "pbs_test" };
    renderBrowserPane(`${STUDIO_PATH}&wr=wr_1&active=act_failed`);
    selectBrowserTab(await screen.findByRole("tab", { name: "Browser" }));

    const shot = screen.getByTestId("hero-screenshot");
    expect(JSON.parse(shot.getAttribute("data-selection") ?? "{}")).toEqual({
      kind: "action",
      artifactId: null,
      stepId: "step_1",
      actionOrder: 1,
      workflowRunBlockId: "wrb_1",
    });
  });

  it("stays live for an executing block run in the debug session", () => {
    seedRun({ status: Status.Running, browserSessionId: "pbs_test" });
    mocks.debugSession = { browser_session_id: "pbs_test" };
    renderBrowserPane(`${STUDIO_PATH}&wr=wr_1&bl=Block%201`);

    expect(screen.getByTestId("browser-pane-stream-slot")).toBeTruthy();
    expect(screen.queryByTestId("run-live-stream")).toBeNull();
  });

  it("keeps the live debug browser after a block run finalizes", () => {
    seedRun({
      status: Status.Completed,
      browserSessionId: "pbs_test",
      recordingUrl: "https://r.test/1.mp4",
    });
    mocks.debugSession = { browser_session_id: "pbs_test" };
    renderBrowserPane(`${STUDIO_PATH}&wr=wr_1&bl=Block%201`);

    expect(screen.getByTestId("browser-pane-stream-slot")).toBeTruthy();
  });

  it("streams a running full run through its own run stream", () => {
    seedRun({ status: Status.Running, browserSessionId: "pbs_run" });
    mocks.debugSession = { browser_session_id: "pbs_test" };
    renderBrowserPane(`${STUDIO_PATH}&wr=wr_1`);

    const stream = screen.getByTestId("run-live-stream");
    expect(stream.getAttribute("data-run")).toBe("wr_1");
    expect(stream.getAttribute("data-session")).toBe("pbs_run");
    expect(stream.getAttribute("data-interactive")).toBe("no");
    expect(screen.queryByTestId("browser-pane-stream-slot")).toBeNull();
  });

  it("follows the latest run's own stream in the edit-context status", () => {
    // No run in the URL, but the latest run is running outside the debug
    // session, so Live streams that run; a running run alone isn't Live.
    seedRun({ status: Status.Running, browserSessionId: "pbs_run" });
    mocks.debugSession = { browser_session_id: "pbs_test" };
    renderBrowserPane(STUDIO_PATH);

    expect(screen.getByTestId("browser-pane-live-status").textContent).toBe(
      "Starting browser…",
    );
    expect(screen.getByTestId("browser-pane-run-cue").textContent).toBe(
      "Run browser",
    );
    expect(screen.queryByRole("tab", { name: "Screenshots" })).toBeNull();

    // A browser that is up shows its picture; the header adds no Live badge.
    fireEvent.click(screen.getByRole("button", { name: "emit run live" }));
    expect(screen.queryByTestId("browser-pane-live-status")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "emit run stopped" }));
    expect(screen.getByTestId("browser-pane-live-status").textContent).toBe(
      "Browser stopped",
    );
  });

  it("does not call a run on a registered external browser stopped", () => {
    seedRun({ status: Status.Running, browserSessionId: "pbs_run" });
    mocks.debugSession = { browser_session_id: "pbs_test" };
    mocks.streamExternal = true;
    renderBrowserPane(STUDIO_PATH);

    fireEvent.click(screen.getByRole("button", { name: "emit run stopped" }));
    expect(screen.getByTestId("browser-pane-live-status").textContent).toBe(
      "No live view",
    );
  });

  it("ignores stream state reported for a different run", () => {
    seedRun({ status: Status.Running, browserSessionId: "pbs_run" });
    mocks.debugSession = { browser_session_id: "pbs_test" };
    useStudioBrowserStore.getState().setRunStreamState("live", "wr_other");
    renderBrowserPane(STUDIO_PATH);

    expect(screen.getByTestId("browser-pane-live-status").textContent).toBe(
      "Starting browser…",
    );
  });

  it("says the latest run is queued, not starting a browser, while it waits", () => {
    seedRun({ status: Status.Queued, browserSessionId: "pbs_run" });
    mocks.debugSession = { browser_session_id: "pbs_test" };
    renderBrowserPane(STUDIO_PATH);

    expect(screen.getByTestId("stream-status").textContent).toContain(
      "Run queued",
    );
    expect(screen.getByTestId("browser-pane-live-status").textContent).toBe(
      "Run queued",
    );
  });

  it("shows the editing browser's status, not run tabs, while editing", () => {
    seedRun({ status: Status.Completed });
    useSettingsStore.setState({ isLoadingABrowser: true });
    renderBrowserPane(STUDIO_PATH);

    expect(screen.getByTestId("browser-pane-live-status").textContent).toBe(
      "Starting browser…",
    );

    // In studio the route's loading flag never clears, and a run's own stream
    // leaves the global "using a browser" flag behind; only the studio
    // stream's readiness for this session means the browser is up.
    mocks.debugSession = { browser_session_id: "pbs_test" };
    act(() =>
      useSettingsStore.setState({
        isUsingABrowser: true,
        browserSessionId: "pbs_run",
      }),
    );
    expect(screen.getByTestId("browser-pane-live-status").textContent).toBe(
      "Starting browser…",
    );
    act(() => useStudioBrowserStore.getState().setDebugReconnecting(true));
    expect(screen.getByTestId("browser-pane-live-status").textContent).toBe(
      "Reconnecting…",
    );
    act(() => useStudioBrowserStore.getState().setDebugReconnecting(false));

    act(() =>
      useStudioBrowserStore.getState().setDebugStreamState("live", "pbs_test"),
    );
    expect(screen.queryByTestId("browser-pane-live-status")).toBeNull();
    expect(screen.queryByTestId("browser-pane-run-cue")).toBeNull();
    expect(screen.queryByRole("tablist", { name: "Browser view" })).toBeNull();
  });

  it("says the editing browser stopped once its stream gives up", () => {
    seedRun({ status: Status.Completed });
    mocks.debugSession = { browser_session_id: "pbs_test" };
    renderBrowserPane(STUDIO_PATH);

    act(() =>
      useStudioBrowserStore
        .getState()
        .setDebugStreamState("stopped", "pbs_test"),
    );
    const status = screen.getByRole("status");
    expect(status.textContent).toBe("Browser stopped");
    expect(status.getAttribute("title")).toContain("Restart browser");
  });

  it("makes a paused run's stream interactive (human input)", () => {
    seedRun({ status: Status.Paused, browserSessionId: "pbs_run" });
    renderBrowserPane(`${STUDIO_PATH}&wr=wr_1`);

    expect(
      screen.getByTestId("run-live-stream").getAttribute("data-interactive"),
    ).toBe("yes");
  });

  it("waits for a queued full run instead of mounting its stream", () => {
    seedRun({ status: Status.Queued });
    renderBrowserPane(`${STUDIO_PATH}&wr=wr_1`);

    expect(screen.getByTestId("stream-status").textContent).toContain(
      "Run queued",
    );
    expect(screen.queryByTestId("run-live-stream")).toBeNull();
  });

  it("says the browser is starting only until the run names one, in header and body alike", async () => {
    mocks.debugSession = { browser_session_id: "pbs_test" };
    seedRun({ status: Status.Created });
    const { unmount } = renderBrowserPane(STUDIO_PATH);
    expect(screen.getByTestId("stream-status").textContent).toContain(
      "Starting the browser",
    );
    expect(screen.getByTestId("browser-pane-live-status").textContent).toBe(
      "Starting the browser",
    );
    expect(
      screen.getByTestId("browser-pane-live-status").querySelector("svg"),
    ).not.toBeNull();
    unmount();

    seedRun({ status: Status.Created, browserSessionId: "pbs_run" });
    const { unmount: unmountReady } = renderBrowserPane(STUDIO_PATH);
    expect(screen.getByTestId("stream-status").textContent).toContain(
      "Browser ready",
    );
    expect(screen.getByTestId("browser-pane-live-status").textContent).toBe(
      "Browser ready",
    );
    expect(
      screen.getByTestId("browser-pane-live-status").querySelector("svg"),
    ).toBeNull();
    unmountReady();

    // An Ember test getting its own browser replaces the previous run's
    // recording and the debug browser until the run it started has loaded.
    seedRun({
      status: Status.Completed,
      recordingUrl: "https://example.com/recording.webm",
    });
    useStudioBrowserStore.setState({
      emberTurnActive: true,
      emberTestStart: { workflowRunId: null },
    });
    renderBrowserPane(`${STUDIO_PATH}&wr=wr_1&wrs=ember`);
    expect(screen.getByTestId("stream-status").textContent).toContain(
      "Starting the browser",
    );
    expect(screen.getByTestId("browser-pane-live-status").textContent).toBe(
      "Starting the browser",
    );
    expect(screen.queryByTestId("browser-pane-stream-slot")).toBeNull();
    expect(screen.queryByTestId("hero-recording")).toBeNull();

    act(() =>
      useStudioBrowserStore.setState({
        emberTestStart: { workflowRunId: "wr_1" },
      }),
    );
    await waitFor(() =>
      expect(useStudioBrowserStore.getState().emberTestStart).toBeNull(),
    );
    expect(screen.queryByText("Starting the browser")).toBeNull();
  });

  it("offers no record button in the studio browser header", () => {
    mocks.debugSession = { browser_session_id: "pbs_test" };
    renderBrowserPane(STUDIO_PATH);

    expect(
      screen.queryByRole("button", { name: "Demonstrate task" }),
    ).toBeNull();
  });

  it("hides replay pills a run has nothing for, and restores them as artifacts arrive", () => {
    seedRun({ status: Status.Running, browserSessionId: "pbs_test" });
    mocks.timeline = [];
    mocks.debugSession = { browser_session_id: "pbs_test" };
    const { rerenderPane } = renderBrowserPane(
      `${STUDIO_PATH}&wr=wr_1&view=recording`,
    );
    // Nothing captured yet: a running run offers no replay pills either.
    expect(screen.queryByRole("tab", { name: "Recording" })).toBeNull();
    expect(screen.queryByRole("tab", { name: "Screenshots" })).toBeNull();

    mocks.workflowRun = Object.assign({}, mocks.workflowRun, {
      status: Status.Completed,
    });
    rerenderPane();
    expect(screen.queryByRole("tab", { name: "Recording" })).toBeNull();
    expect(screen.queryByRole("tab", { name: "Screenshots" })).toBeNull();
    expect(screen.queryByText("No recording for this run")).toBeNull();
    expect(screen.getByTestId("browser-pane-stream-slot")).toBeTruthy();

    // A persistent session uploads its recording when it closes, after the run.
    mocks.workflowRun = Object.assign({}, mocks.workflowRun, {
      recording_urls: ["https://r.test/1.mp4"],
    });
    rerenderPane();
    expect(screen.getByTestId("hero-recording")).toBeTruthy();
    expect(screen.queryByRole("tab", { name: "Screenshots" })).toBeNull();
  });

  it.each([
    {
      name: "an earlier step's screenshot, none on the last step",
      timeline: () => [
        buildBlockItem(
          buildBlock({
            actions: [
              buildAction({
                action_id: "act_2",
                step_id: "step_2",
                screenshot_artifact_id: null,
              }),
              buildAction({
                action_id: "act_1",
                step_id: "step_1",
                screenshot_artifact_id: null,
              }),
            ],
          }),
        ),
      ],
      artifacts: { "step/step_1/": "screenshot_action" },
    },
  ])(
    "keeps Screenshots for a finished run with $name",
    async ({ timeline, artifacts }) => {
      seedRun({
        status: Status.Completed,
        recordingUrl: "https://r.test/1.mp4",
      });
      mocks.timeline = timeline();
      mocks.artifactsByUrl = Object.fromEntries(
        Object.entries(artifacts).map(([url, type]) => [
          url,
          [{ artifact_id: "art_x", artifact_type: type }],
        ]),
      );
      mocks.debugSession = { browser_session_id: "pbs_test" };
      renderBrowserPane(`${STUDIO_PATH}&wr=wr_1`);
      // Let any artifact lookups settle, so a pill kept only while loading fails.
      await act(() => new Promise((resolve) => setTimeout(resolve, 50)));

      expect(screen.getByRole("tab", { name: "Screenshots" })).toBeTruthy();
    },
  );

  it("offers Screenshots for a block only once that block has one", async () => {
    // wrb_B, the last block, captured nothing; the earlier wrb_A has an LLM screenshot.
    const timeline = () => [
      buildBlockItem(
        buildBlock({
          workflow_run_block_id: "wrb_B",
          block_type: "text_prompt",
          created_at: "2026-01-01T00:01:00Z",
        }),
      ),
      buildBlockItem(buildBlock({ workflow_run_block_id: "wrb_A" })),
    ];
    seedRun({ status: Status.Completed });
    mocks.timeline = timeline();
    mocks.artifactsByUrl = {
      "workflow_run_block/wrb_A/": [
        { artifact_id: "art_a", artifact_type: "screenshot_llm" },
      ],
    };
    mocks.debugSession = { browser_session_id: "pbs_test" };
    renderBrowserPane(`${STUDIO_PATH}&wr=wr_1`);
    await act(() => new Promise((resolve) => setTimeout(resolve, 50)));
    expect(screen.queryByRole("tab", { name: "Screenshots" })).toBeNull();
    expect(screen.queryByText("Screenshot unavailable.")).toBeNull();

    cleanup();
    mocks.timeline = [];
    renderBrowserPane(`${STUDIO_PATH}&wr=wr_1`);
    // With nothing to replay, the debug browser stays reachable.
    expect(screen.getByRole("tab", { name: "Debug browser" })).toBeTruthy();

    cleanup();
    mocks.timeline = timeline();
    renderBrowserPane(`${STUDIO_PATH}&wr=wr_1&active=wrb_A`);
    expect(
      await screen.findByRole("tab", { name: "Screenshots" }),
    ).toBeTruthy();
  });

  it("never strands a finished run with nothing to replay and no debug browser on an endless warm-up", () => {
    seedRun({ status: Status.Running, browserSessionId: "pbs_run" });
    mocks.timeline = [];
    const { rerenderPane } = renderBrowserPane(`${STUDIO_PATH}&wr=wr_1`);
    selectBrowserTab("Live");

    mocks.workflowRun = Object.assign({}, mocks.workflowRun, {
      status: Status.Completed,
    });
    rerenderPane();
    expect(screen.queryByRole("tab", { name: "Debug browser" })).toBeNull();
    expect(screen.queryByText("Warming up your browser")).toBeNull();
    expect(screen.getByText("No screenshots for this run")).toBeTruthy();
  });

  it("sends a remembered Recording view to Screenshots when the finished run has no recording", () => {
    seedRun({ status: Status.Completed });
    mocks.debugSession = { browser_session_id: "pbs_test" };
    renderBrowserPane(`${STUDIO_PATH}&wr=wr_1&view=recording`);

    expect(screen.queryByRole("tab", { name: "Recording" })).toBeNull();
    expect(screen.getByTestId("hero-screenshot")).toBeTruthy();
  });

  it("keeps an archived recording's pill live and explains it in the body", () => {
    seedRun({ status: Status.Completed });
    mocks.workflowRun = Object.assign({}, mocks.workflowRun, {
      recording_archived: true,
    });
    renderBrowserPane(`${STUDIO_PATH}&wr=wr_1`);

    const tab = screen.getByRole("tab", { name: "Recording" });
    expect((tab as HTMLButtonElement).disabled).toBe(false);
    selectBrowserTab("Recording");
    expect(screen.getByText("Recording archived")).toBeTruthy();
  });

  it("opens the recording requested by a legacy deep link", () => {
    seedRun({
      status: Status.Failed,
      recordingUrl: "https://r.test/1.mp4",
    });
    mocks.debugSession = { browser_session_id: "pbs_test" };
    renderBrowserPane(`${STUDIO_PATH}&wr=wr_1&view=recording`);

    expect(screen.getByTestId("hero-recording")).toBeTruthy();
    expect(useStudioBrowserStore.getState().view).toBe("recording");
  });

  it("flags a queued block run on the live debug stream", () => {
    seedRun({ status: Status.Queued, browserSessionId: "pbs_test" });
    mocks.debugSession = { browser_session_id: "pbs_test" };
    renderBrowserPane(`${STUDIO_PATH}&wr=wr_1&bl=Block%201`);

    expect(screen.getByTestId("browser-pane-stream-slot")).toBeTruthy();
    expect(screen.getByText(/Run queued/)).toBeTruthy();
  });
});

describe("BrowserTab pills and selection sync", () => {
  it("keeps explicit view controls authoritative during Ember focus", () => {
    seedRun({
      status: Status.Completed,
      browserSessionId: "pbs_test",
      recordingUrl: "https://r.test/1.mp4",
    });
    mocks.debugSession = { browser_session_id: "pbs_test" };
    renderBrowserPane(`${STUDIO_PATH}&wr=wr_1&wrs=ember`);

    expect(screen.getByTestId("browser-pane-stream-slot")).toBeTruthy();

    selectBrowserTab("Screenshots");
    expect(screen.getByTestId("hero-screenshot")).toBeTruthy();

    selectBrowserTab("Recording");
    expect(screen.getByTestId("hero-recording")).toBeTruthy();

    selectBrowserTab("Live browser");
    expect(screen.getByTestId("browser-pane-stream-slot")).toBeTruthy();
  });

  it("switches views from the header tabs", () => {
    seedRun({ status: Status.Completed, recordingUrl: "https://r.test/1.mp4" });
    mocks.debugSession = { browser_session_id: "pbs_test" };
    renderBrowserPane(`${STUDIO_PATH}&wr=wr_1`);

    expect(screen.getByTestId("hero-recording")).toBeTruthy();

    selectBrowserTab("Screenshots");
    expect(screen.getByTestId("hero-screenshot")).toBeTruthy();

    selectBrowserTab("Recording");
    expect(screen.getByTestId("hero-recording")).toBeTruthy();
  });

  it("returns to the selected step when the timeline re-pins it", () => {
    seedRun({ status: Status.Completed, browserSessionId: "pbs_test" });
    mocks.debugSession = { browser_session_id: "pbs_test" };
    renderBrowserPane(`${STUDIO_PATH}&wr=wr_1&active=act_1`);

    const action = { name: "Clicked on the page" };
    expect(screen.getByRole("heading", action)).toBeTruthy();

    selectBrowserTab("Live browser");
    expect(screen.getByTestId("browser-pane-stream-slot")).toBeTruthy();

    // A timeline click pins the frame (even the already-selected one); the
    // pane hands the view back to the machine, which lands on the action.
    act(() => {
      useRunViewStore.getState().pinFrame("act_1");
    });
    expect(screen.getByRole("heading", action)).toBeTruthy();
  });

  it("hides the debug-browser menu while the run's own stream is shown", () => {
    seedRun({ status: Status.Running, browserSessionId: "pbs_run" });
    mocks.debugSession = { browser_session_id: "pbs_test" };
    renderBrowserPane(`${STUDIO_PATH}&wr=wr_1`);

    expect(screen.getByTestId("run-live-stream")).toBeTruthy();
    expect(
      screen.queryByRole("button", { name: "More browser actions" }),
    ).toBeNull();
  });

  it("keeps session actions in the overflow menu, with Restart destructive and confirmed", async () => {
    mocks.debugSession = { browser_session_id: "pbs_test" };
    const reload = vi.fn();
    useStudioBrowserStore.setState({ reload });
    renderBrowserPane(STUDIO_PATH);

    expect(screen.queryByLabelText("Reconnect browser stream")).toBeNull();
    const openMenu = () =>
      fireEvent.pointerDown(
        screen.getByRole("button", { name: "More browser actions" }),
        { button: 0, ctrlKey: false },
      );

    openMenu();
    for (const name of ["Reconnect stream", "Open in new tab"]) {
      expect(
        (await screen.findByRole("menuitem", { name })).className,
      ).not.toContain("text-destructive");
    }
    fireEvent.click(screen.getByRole("menuitem", { name: "Reconnect stream" }));
    expect(reload).toHaveBeenCalledOnce();

    openMenu();
    const restart = await screen.findByRole("menuitem", {
      name: "Restart browser…",
    });
    expect(restart.className).toContain("text-destructive");
    fireEvent.click(restart);
    expect(await screen.findByText("Restart this browser?")).toBeTruthy();

    // Keyboard users land back on the ⋯ that opened the dialog, not <body>.
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await waitFor(() => {
      expect(document.activeElement).toBe(
        screen.getByRole("button", { name: "More browser actions" }),
      );
    });
  });

  it("marks the resolved view's tab as selected", () => {
    seedRun({ status: Status.Completed, recordingUrl: "https://r.test/1.mp4" });
    mocks.debugSession = { browser_session_id: "pbs_test" };
    renderBrowserPane(`${STUDIO_PATH}&wr=wr_1`);

    expect(
      screen
        .getByRole("tab", { name: "Recording" })
        .getAttribute("aria-selected"),
    ).toBe("true");
    expect(
      screen
        .getByRole("tab", { name: "Screenshots" })
        .getAttribute("aria-selected"),
    ).toBe("false");
  });

  it("offers a finished run that ran in its own browser only its replays", () => {
    seedRun({ status: Status.Completed, recordingUrl: "https://r.test/1.mp4" });
    mocks.debugSession = { browser_session_id: "pbs_test" };
    useStudioBrowserStore.setState({ view: "live" });
    renderBrowserPane(`${STUDIO_PATH}&wr=wr_1`);

    // The debug browser is a different page from the one this run used.
    expect(
      screen.getAllByRole("tab").map((tab) => tab.getAttribute("aria-label")),
    ).toEqual(["Recording", "Screenshots"]);
    expect(screen.getByTestId("hero-recording")).toBeTruthy();
    expect(screen.queryByTestId("browser-pane-stream-slot")).toBeNull();
  });

  it("keeps the Live pill while the inspected run is still running", () => {
    seedRun({ status: Status.Running, browserSessionId: "pbs_run" });
    mocks.debugSession = { browser_session_id: "pbs_test" };
    renderBrowserPane(`${STUDIO_PATH}&wr=wr_1`);

    expect(screen.getByRole("tab", { name: "Live" })).toBeTruthy();
    expect(screen.queryByRole("tab", { name: "Debug browser" })).toBeNull();
  });
});

it("keeps the shared browser visible during a retry wait", () => {
  seedRun({ status: Status.Failed, browserSessionId: "pbs_test" });
  mocks.workflowRun = Object.assign({}, mocks.workflowRun, {
    retry_pending: true,
  });
  mocks.debugSession = { browser_session_id: "pbs_test" };
  renderBrowserPane(STUDIO_PATH);
  expect(screen.getByTestId("browser-pane-stream-slot")).toBeTruthy();
  expect(screen.queryByText("Retry pending")).toBeNull();
});
