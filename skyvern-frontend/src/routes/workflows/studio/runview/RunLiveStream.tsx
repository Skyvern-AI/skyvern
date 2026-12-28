import {
  EXTERNAL_BROWSER_DIAGNOSTIC,
  StreamStatusPanel,
} from "@/routes/streaming/StreamDiagnostics";
import type { StreamStateChangeHandler } from "@/routes/streaming/streamState";
import type { Status, WorkflowRunRetryFields } from "@/api/types";
import {
  getRunAttemptKey,
  runIsRetryWaiting,
} from "../../workflowRun/runRetryState";
import { useEffect } from "react";

import { useExternalBrowserSession } from "@/hooks/useExternalBrowserSession";
import { BrowserSessionStream } from "@/routes/browserSessions/BrowserSessionStream";

import { WorkflowRunStream } from "../../workflowRun/WorkflowRunStream";

type RunLiveStreamProps = {
  workflowRunId: string;
  run?: { workflow_run_id: string; status: Status } & WorkflowRunRetryFields;
  browserSessionId: string | null;
  interactive: boolean;
  onUrlChange?: (url: string) => void;
  onStreamStateChange?: StreamStateChangeHandler;
};

/**
 * Live browser for a workflow run, mirroring WorkflowRunOverview: the session's
 * screencast when the run has a browser session, the per-run stream otherwise.
 */
export function RunLiveStream(props: RunLiveStreamProps) {
  if (props.run && runIsRetryWaiting(props.run)) {
    return (
      <StreamStatusPanel
        diagnostic={{
          title: "Retry pending",
          detail: "The live view reconnects when the next attempt starts.",
          pending: true,
        }}
      />
    );
  }
  return (
    <RunLiveStreamForAttempt
      key={props.run ? getRunAttemptKey(props.run) : props.workflowRunId}
      {...props}
    />
  );
}

function RunLiveStreamForAttempt({
  workflowRunId,
  browserSessionId,
  interactive,
  onUrlChange,
  onStreamStateChange,
}: RunLiveStreamProps) {
  const { isExternal, isLookupPending } =
    useExternalBrowserSession(browserSessionId);

  useEffect(() => {
    if (browserSessionId && isExternal) {
      onStreamStateChange?.("stopped", browserSessionId);
    }
  }, [browserSessionId, isExternal, onStreamStateChange]);

  if (browserSessionId) {
    if (isLookupPending) {
      return null;
    }

    if (isExternal) {
      return <StreamStatusPanel diagnostic={EXTERNAL_BROWSER_DIAGNOSTIC} />;
    }

    // The per-run stream is fed only by display capture on the worker, which stops as soon as a
    // run has a browser_session_id — so a session-backed run must stream the session itself.
    return (
      <BrowserSessionStream
        key={browserSessionId}
        browserSessionId={browserSessionId}
        interactive={interactive}
        showControlButtons={interactive}
        showConsole={interactive}
        onUrlChange={onUrlChange}
        onStreamStateChange={onStreamStateChange}
        centered
      />
    );
  }

  return (
    <WorkflowRunStream
      workflowRunId={workflowRunId}
      alwaysShowStream
      interactive={interactive}
      showControlButtons={interactive}
      showConsole={interactive}
      onUrlChange={onUrlChange}
      onStreamStateChange={onStreamStateChange}
      centered
    />
  );
}
