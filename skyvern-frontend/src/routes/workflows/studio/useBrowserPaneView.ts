import { useCallback, useEffect, useRef } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { getClient } from "@/api/AxiosClient";
import { useCredentialGetter } from "@/hooks/useCredentialGetter";
import type { BrowserSession } from "@/routes/workflows/types/browserSessionTypes";
import { useWorkflowPermanentId } from "@/routes/workflows/WorkflowPermanentIdContext";

import { useRecordingLauncherStore } from "@/store/useRecordingLauncherStore";
import { useRunViewStore } from "@/store/RunViewStore";
import {
  useStudioBrowserStore,
  type BrowserPaneViewIntent,
} from "@/store/useStudioBrowserStore";

import { useDebugSessionQuery } from "../hooks/useDebugSessionQuery";
import {
  resolveBrowserPaneView,
  resolveReplayAvailability,
  resolveLiveSurface,
  type BrowserPaneView,
  type LiveSurface,
} from "./browserPaneView";
import {
  emberBrowserFocusSessionId,
  SYSTEM_RUN_FOCUS_PARAM,
  toReadableSearch,
} from "./panes";
import type { BlockInPane } from "./runview/BlockResultViews";
import { useRunVisuals, type RunVisuals } from "./useRunVisuals";
import { useStudioInspectedRun } from "./useStudioInspectedRun";
import { useStudioPanes } from "./useStudioPanes";

type BrowserPaneViewState = {
  view: BrowserPaneView;
  setView: (view: BrowserPaneViewIntent) => void;
  visuals: RunVisuals;
  // The selected block's result while the pane shows it in place of the browser.
  blockResult: BlockInPane | null;
  runId: string | undefined;
  // The URL names the run, so the pane is inspecting it rather than falling
  // back to the workflow's latest run in the edit context.
  inspectingRun: boolean;
  debugBrowserSessionId: string | null;
  // The debug browser runs on this desktop machine, which has no stream.
  debugMachineId: string | null;
  // The inspected run executes in the live debug session, so its live view is
  // the shared singleton stream — never a second socket to the same browser.
  runInDebugSession: boolean;
  // What the Live view shows: the shared debug-session singleton, or the
  // inspected run's own per-run stream (running outside the debug session).
  liveSurface: LiveSurface;
  // The open running browser the chat switched to; the Live view shows it in place of the debug browser.
  runningBrowserSessionId: string | null;
  emberBrowserFocused: boolean;
  // The inspected run's own browser is known to be closed; false while it is open or not yet read.
  runBrowserClosed: boolean;
  recordingAvailable: boolean;
  screenshotsAvailable: boolean;
  liveAvailable: boolean;
};

/**
 * Run-aware Browser pane state: which of Live / Recording / Screenshots the
 * pane shows, resolved from the pill intent and the inspected run. Shared by
 * the pane body and its header chrome (queries dedupe via react-query).
 */
export function useBrowserPaneView(): BrowserPaneViewState {
  const workflowPermanentId = useWorkflowPermanentId();
  const [searchParams] = useSearchParams();
  const navigate = useNavigate();
  const { openPane, resolveLivePanes } = useStudioPanes();
  const { runId, explicit } = useStudioInspectedRun();
  const visuals = useRunVisuals(runId, explicit);
  const { data: debugSession } = useDebugSessionQuery({
    workflowPermanentId,
    enabled: false,
  });
  const debugBrowserSessionId = debugSession?.browser_session_id ?? null;
  const debugMachineId = debugSession?.desktop_machine_id ?? null;
  const intent = useStudioBrowserStore((s) => s.view);
  const setViewIntent = useStudioBrowserStore((s) => s.setView);
  const pinNonce = useRunViewStore((s) => s.pinNonce);
  const demonstrationBrowserSessionId = useRecordingLauncherStore(
    (s) => s.demonstrationBrowserSessionId,
  );
  const userDrivingDebugBrowser =
    demonstrationBrowserSessionId !== null &&
    demonstrationBrowserSessionId === debugBrowserSessionId;
  const recordingDeepLink = searchParams.get("view") === "recording";

  // Timeline selection outranks a pinned pill: a step click (?active= change or
  // a re-pin of the same step) or a run swap hands the pane back to the machine,
  // which lands on Screenshots for a pinned step and Live for a fresh run.
  const activeParam = searchParams.get("active");
  const syncRef = useRef({
    activeParam,
    pinNonce,
    runId,
    userDrivingDebugBrowser,
  });
  useEffect(() => {
    const prev = syncRef.current;
    const manualControlStarted =
      userDrivingDebugBrowser && !prev.userDrivingDebugBrowser;
    if (
      prev.activeParam !== activeParam ||
      prev.pinNonce !== pinNonce ||
      prev.runId !== runId ||
      manualControlStarted
    ) {
      const pickedStep =
        prev.pinNonce !== pinNonce &&
        activeParam === useRunViewStore.getState().pinnedFrameId &&
        prev.activeParam === activeParam &&
        !useRunViewStore.getState().pinnedAutomatically;
      if (!recordingDeepLink || pickedStep) {
        setViewIntent("auto");
      }
    }
    syncRef.current = { activeParam, pinNonce, runId, userDrivingDebugBrowser };
  }, [
    activeParam,
    pinNonce,
    runId,
    userDrivingDebugBrowser,
    recordingDeepLink,
    setViewIntent,
  ]);

  const appliedRecordingDeepLinkRef = useRef<string | undefined>(undefined);
  useEffect(() => {
    if (!recordingDeepLink) {
      appliedRecordingDeepLinkRef.current = undefined;
      return;
    }
    if (!runId || appliedRecordingDeepLinkRef.current === runId) {
      return;
    }
    appliedRecordingDeepLinkRef.current = runId;
    setViewIntent("recording");
  }, [recordingDeepLink, runId, setViewIntent]);

  const setView = useCallback(
    (nextView: BrowserPaneViewIntent) => {
      setViewIntent(nextView);
      const next = new URLSearchParams(searchParams);
      if (nextView === "recording") {
        next.set("view", "recording");
        if (!resolveLivePanes().includes("browser")) openPane("browser");
      } else if (next.get("view") === "recording") {
        next.delete("view");
      }
      navigate({ search: toReadableSearch(next) }, { replace: true });
    },
    [navigate, openPane, resolveLivePanes, searchParams, setViewIntent],
  );

  const runInDebugSession =
    visuals.workflowRun?.browser_session_id != null &&
    visuals.workflowRun.browser_session_id === debugBrowserSessionId;
  const blockRunInDebugSession = searchParams.has("bl") && runInDebugSession;
  const emberTurnActive = useStudioBrowserStore((s) => s.emberTurnActive);
  const emberFocusSessionId = emberTurnActive
    ? emberBrowserFocusSessionId(searchParams)
    : null;
  const runBrowserSessionId = visuals.workflowRun?.browser_session_id ?? null;
  const emberOnRunBrowser =
    emberFocusSessionId != null &&
    emberFocusSessionId !== debugBrowserSessionId &&
    emberFocusSessionId === runBrowserSessionId;
  const runBrowserState = useBrowserSessionOpen(
    emberOnRunBrowser || (visuals.finalized && !runInDebugSession)
      ? runBrowserSessionId
      : null,
  );
  const runBrowserOpen = runBrowserState === true;
  const chatBrowserSessionId = useStudioBrowserStore(
    (s) => s.emberRunningBrowserSessionId,
  );
  const runningBrowserSessionId =
    useBrowserSessionOpen(
      chatBrowserSessionId !== debugBrowserSessionId
        ? chatBrowserSessionId
        : null,
      30_000,
    ) === true
      ? chatBrowserSessionId
      : null;
  const emberBrowserSurface =
    emberFocusSessionId == null
      ? null
      : emberFocusSessionId === debugBrowserSessionId
        ? "debug"
        : emberOnRunBrowser && runBrowserOpen
          ? "run"
          : null;
  const emberBrowserFocused = emberBrowserSurface != null;
  // Until the turn ends and hands this browser to Studio or closes it, it holds the page the test ended on.
  const runBrowserOpenInTurn =
    emberTurnActive &&
    visuals.finalized &&
    !runInDebugSession &&
    runBrowserOpen;

  // The URL change to the started run commits in a router transition after the
  // store update, and the run query withholds the previous run until the new
  // one loads, so the starting state holds until the started run is loaded.
  const emberTestStart = useStudioBrowserStore((s) => s.emberTestStart);
  const setEmberTestStart = useStudioBrowserStore((s) => s.setEmberTestStart);
  const startedRunLoaded =
    emberTestStart?.workflowRunId != null &&
    visuals.workflowRun?.workflow_run_id === emberTestStart.workflowRunId;
  useEffect(() => {
    if (startedRunLoaded) setEmberTestStart(null);
  }, [startedRunLoaded, setEmberTestStart]);
  const emberTestStarting =
    emberTurnActive &&
    emberTestStart != null &&
    !startedRunLoaded &&
    !userDrivingDebugBrowser &&
    (!explicit || searchParams.has(SYSTEM_RUN_FOCUS_PARAM));

  const { recordingAvailable, screenshotsAvailable } =
    resolveReplayAvailability(visuals);

  const result = visuals.blockResult;
  const resolvedView = resolveBrowserPaneView({
    resultAvailable: Boolean(result?.frame),
    codeAvailable: Boolean(result?.script && !result.view?.failed),
    intent,
    recording: userDrivingDebugBrowser,
    scrubbing: visuals.scrubbing,
    inspectingRun: explicit,
    blockRunInDebugSession,
    systemFocused: searchParams.has(SYSTEM_RUN_FOCUS_PARAM),
    emberBrowserFocused,
    runInDebugSession,
    running: visuals.running,
    hasRecording: visuals.recordingUrls.length > 0,
    recordingAvailable,
    // Until it is known whether screenshots exist, route as if they do, so the
    // view doesn't flip away and back; the pill itself waits for the answer.
    screenshotsAvailable: screenshotsAvailable || visuals.screenshotsPending,
    hasDebugSession: debugBrowserSessionId != null,
    failed: visuals.failed,
  });

  const resolvedLiveSurface = resolveLiveSurface({
    recording: userDrivingDebugBrowser,
    emberBrowserSurface:
      emberBrowserSurface ?? (runBrowserOpenInTurn ? "run" : null),
    running: visuals.running,
    runInDebugSession,
    hasRunId: runId != null,
    runningBrowserSelected: runningBrowserSessionId != null,
  });
  const liveSurface = emberTestStarting ? "starting" : resolvedLiveSurface;
  // A finished run offers its replays; the debug browser is a different page, so its tab
  // only stays when the run ran there, while Ember or the user is working in it, or
  // when there is nothing to replay.
  const replayOffered =
    Boolean(result?.frame) ||
    recordingAvailable ||
    screenshotsAvailable ||
    visuals.screenshotsPending;
  const hideDebugOnPastRun =
    explicit &&
    visuals.finalized &&
    !runInDebugSession &&
    !emberBrowserFocused &&
    !userDrivingDebugBrowser &&
    replayOffered &&
    liveSurface === "debug";
  // Same order as resolveBrowserPaneView's replay fallback.
  const replayView = result?.frame
    ? "result"
    : visuals.recordingUrls.length > 0 && !visuals.failed
      ? "recording"
      : screenshotsAvailable || visuals.screenshotsPending
        ? "screenshots"
        : recordingAvailable
          ? "recording"
          : "screenshots";
  const view = emberTestStarting
    ? "live"
    : hideDebugOnPastRun && resolvedView === "live"
      ? replayView
      : resolvedView;

  return {
    view,
    setView,
    visuals,
    blockResult:
      view === "result" || (view === "screenshots" && !result?.frame)
        ? result
        : null,
    runId,
    inspectingRun: explicit,
    debugBrowserSessionId,
    debugMachineId,
    runInDebugSession,
    liveSurface,
    runningBrowserSessionId,
    emberBrowserFocused,
    runBrowserClosed: runBrowserState === false,
    recordingAvailable,
    screenshotsAvailable,
    liveAvailable:
      !hideDebugOnPastRun &&
      (visuals.running ||
        debugBrowserSessionId != null ||
        emberBrowserFocused ||
        runningBrowserSessionId != null),
  };
}

// Same key as the other session reads, so they share one fetch; polled because a run's browser can close later.
// Null until the session is read.
function useBrowserSessionOpen(
  browserSessionId: string | null,
  pollMs = 5000,
): boolean | null {
  const credentialGetter = useCredentialGetter();
  const { data } = useQuery<BrowserSession>({
    queryKey: ["browserSession", browserSessionId],
    queryFn: async () => {
      const client = await getClient(credentialGetter, "sans-api-v1");
      return client
        .get(`/browser_sessions/${browserSessionId}`)
        .then((response) => response.data);
    },
    enabled: browserSessionId != null,
    staleTime: 0,
    refetchInterval: (query) =>
      query.state.data?.completed_at || query.state.status === "error"
        ? false
        : pollMs,
  });
  if (
    browserSessionId == null ||
    data?.browser_session_id !== browserSessionId
  ) {
    return null;
  }
  return !data.completed_at;
}
