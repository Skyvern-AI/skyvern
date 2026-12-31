import { runIsRetryWaiting } from "../workflowRun/runRetryState";
import { useCallback } from "react";
import { ClockIcon } from "@radix-ui/react-icons";
import { usePostHog } from "posthog-js/react";

import { BrowserSessionStream } from "@/routes/browserSessions/BrowserSessionStream";
import { StreamStatusPanel } from "@/routes/streaming/StreamDiagnostics";
import type { StreamState } from "@/routes/streaming/streamState";
import { usePageSlots } from "@/store/PageSlots";
import { useStudioBrowserStore } from "@/store/useStudioBrowserStore";

import { runStarting, runStartupPlaceholder } from "./browserPaneView";
import {
  BROWSER_START_FAILURE_MESSAGES,
  BrowserStartFailureActions,
  useBrowserStartFailure,
} from "./browserStartFailure";
import { ResultDrawing } from "./runview/ResultDrawing";
import { BlockResultPane } from "./runview/BlockResultViews";
import { HeroRecording } from "./runview/HeroRecording";
import { HeroScreenshot } from "./runview/HeroScreenshot";
import { ScriptView } from "./runview/ScriptView";
import { RunLiveStream } from "./runview/RunLiveStream";
import { useBrowserPaneView } from "./useBrowserPaneView";
import { useStudioShellContext } from "./StudioShellContext";

/**
 * Browser pane body of the studio shell — the run-aware visual surface. Live
 * shows the persistent debug browser (the shell re-parents the singleton stream
 * into this pane's slot) or the inspected run's own live stream; Recording and
 * Screenshots replay the inspected run. The view machine lives in
 * useBrowserPaneView; the pane chrome header hosts the pills and stream controls.
 */
export function BrowserTab() {
  const { setBrowserStreamSlot } = useStudioShellContext();
  const {
    view,
    visuals,
    blockResult,
    runId,
    debugBrowserSessionId,
    debugMachineId,
    runInDebugSession,
    liveSurface,
    runningBrowserSessionId,
  } = useBrowserPaneView();
  const startFailure = useBrowserStartFailure();
  const postHog = usePostHog();
  const {
    firstRunWaitCard: FirstRunWaitCard,
    machineBrowserPanel: MachineBrowserPanel,
  } = usePageSlots();
  const showsComputer = useStudioBrowserStore((s) => s.showsComputer);
  const setRunStreamState = useStudioBrowserStore((s) => s.setRunStreamState);
  const setRunningBrowserStreamState = useStudioBrowserStore(
    (s) => s.setEmberRunningBrowserStreamState,
  );

  const {
    workflowRun,
    executing,
    provisioning,
    isPaused,
    recordingUrls,
    heroSelection,
  } = visuals;

  const onRecordingPlay = useCallback(
    (index: number) => {
      if (!workflowRun) {
        return;
      }
      postHog.capture("run.recording.viewed", {
        org_id: workflowRun.workflow?.organization_id,
        workflow_permanent_id: workflowRun.workflow?.workflow_permanent_id,
        run_id: workflowRun.workflow_run_id,
        recording_index: index,
        recording_count: recordingUrls.length,
      });
    },
    [postHog, workflowRun, recordingUrls.length],
  );

  const onRunStreamStateChange = useCallback(
    (state: StreamState) => {
      if (runId) {
        setRunStreamState(state, runId);
      }
    },
    [runId, setRunStreamState],
  );

  const onRunningBrowserStreamStateChange = useCallback(
    (state: StreamState) => {
      if (runningBrowserSessionId) {
        setRunningBrowserStreamState(state, runningBrowserSessionId);
      }
    },
    [runningBrowserSessionId, setRunningBrowserStreamState],
  );

  // A running run outside the debug session streams through its own per-run
  // socket; everything else lives on the shared debug-session singleton.
  // (The runId check re-narrows for TS; "run" already implies it.)
  const showRunStream = liveSurface === "run" && runId != null;

  return (
    <div className="relative flex h-full min-h-0 w-full items-center justify-center overflow-hidden bg-slate-elevation1">
      {view === "live" ? (
        liveSurface === "starting" ? (
          <StreamStatusPanel diagnostic={runStarting(showsComputer)} />
        ) : showRunStream ? (
          workflowRun && runIsRetryWaiting(workflowRun) ? (
            <StreamStatusPanel
              diagnostic={{
                title: "Retry pending",
                detail:
                  "The live view reconnects when the next attempt starts.",
                pending: true,
              }}
            />
          ) : provisioning && workflowRun ? (
            // Mounting the stream while the run is still queued opens a
            // socket the backend never feeds; wait until it actually runs.
            <StreamStatusPanel
              diagnostic={runStartupPlaceholder(workflowRun, showsComputer)}
              footer={
                FirstRunWaitCard && !showsComputer ? (
                  <FirstRunWaitCard phase="run_provisioning" />
                ) : undefined
              }
            />
          ) : (
            <RunLiveStream
              workflowRunId={runId}
              run={workflowRun}
              browserSessionId={workflowRun?.browser_session_id ?? null}
              interactive={isPaused}
              onStreamStateChange={onRunStreamStateChange}
            />
          )
        ) : liveSurface === "selected" && runningBrowserSessionId ? (
          <BrowserSessionStream
            key={runningBrowserSessionId}
            browserSessionId={runningBrowserSessionId}
            onStreamStateChange={onRunningBrowserStreamStateChange}
            centered
          />
        ) : startFailure ? (
          <StreamStatusPanel
            diagnostic={{
              title: BROWSER_START_FAILURE_MESSAGES[startFailure.kind],
            }}
          >
            <BrowserStartFailureActions failure={startFailure} />
          </StreamStatusPanel>
        ) : debugBrowserSessionId && debugMachineId ? (
          MachineBrowserPanel ? (
            <MachineBrowserPanel machineId={debugMachineId} />
          ) : (
            <StreamStatusPanel
              diagnostic={{ title: "The browser is open on your machine." }}
            />
          )
        ) : debugBrowserSessionId ? (
          <>
            <div
              ref={setBrowserStreamSlot}
              data-testid="browser-pane-stream-slot"
              className="absolute inset-0"
            />
            {provisioning && runInDebugSession ? (
              // A block run can queue behind a running full run
              // (run_sequentially); the debug browser is already live, so
              // say why nothing moves yet.
              <div className="absolute left-3 top-3 flex items-center gap-2 rounded-md bg-black/70 px-3 py-1.5 text-xs text-white backdrop-blur">
                <ClockIcon className="h-3.5 w-3.5 shrink-0" />
                <span>Run queued — waiting to start</span>
              </div>
            ) : null}
          </>
        ) : (
          <StreamStatusPanel
            diagnostic={{
              title: "Warming up your browser",
              detail:
                "Spinning up the debug browser — this only takes a moment.",
              pending: true,
            }}
            footer={
              FirstRunWaitCard ? (
                <FirstRunWaitCard phase="debug_browser_warming" />
              ) : undefined
            }
          />
        )
      ) : view === "recording" ? (
        recordingUrls.length > 0 ? (
          <HeroRecording
            recordingUrls={recordingUrls}
            onPlay={onRecordingPlay}
          />
        ) : (
          // The Recording view is only offered with URLs or an archived recording.
          <StreamStatusPanel
            diagnostic={{
              title: "Recording archived",
              detail: "To request restoration, contact support@skyvern.com.",
            }}
          />
        )
      ) : view === "code" && visuals.blockResult?.script ? (
        <div className="size-full min-w-0 px-6 pb-6 pt-3">
          <ScriptView
            key={visuals.blockResult.block.workflow_run_block_id}
            script={visuals.blockResult.script}
          />
        </div>
      ) : blockResult?.frame?.draw ? (
        <ResultDrawing
          key={blockResult.block.workflow_run_block_id}
          result={blockResult}
        />
      ) : blockResult ? (
        <BlockResultPane
          key={blockResult.block.workflow_run_block_id}
          result={blockResult}
        />
      ) : heroSelection ? (
        <HeroScreenshot selection={heroSelection} running={executing} />
      ) : visuals.finalized ? (
        <StreamStatusPanel
          diagnostic={{
            title: "No screenshots for this run",
            detail: "The run finished without capturing any.",
          }}
        />
      ) : (
        // Nothing has been captured *yet* — the run is still going. Rendered as
        // a bare sentence this was indistinguishable from the finalized empty
        // state above, so a live run read as a dead end.
        <StreamStatusPanel
          diagnostic={{
            title: "Waiting for the first action",
            detail: "Screenshots appear here as the run takes them.",
            pending: true,
          }}
        />
      )}
    </div>
  );
}
