import { Status } from "@/api/types";
import { useWorkflowRunWithWorkflowQuery } from "../hooks/useWorkflowRunWithWorkflowQuery";
import { useCallback, useEffect, useRef, useState } from "react";
import { statusIsNotFinalized } from "@/routes/tasks/types";
import { useCredentialGetter } from "@/hooks/useCredentialGetter";
import { useFeatureFlag } from "@/hooks/useFeatureFlag";
import { DESKTOP_MACHINES_FLAG } from "@/util/featureFlags";
import { useLogging } from "@/hooks/useLogging";
import { useFirstParam } from "@/hooks/useFirstParam";
import { getWebSocketProtocols, hasWebSocketCredential } from "@/util/env";
import { useQueryClient } from "@tanstack/react-query";
import { hasComputerUseBlock } from "@/routes/workflows/runValidation";
import { useCdpInput } from "@/routes/streaming/useCdpInput";
import { generateClientId } from "@/routes/streaming/webSocketParams";
import { InteractiveStreamView } from "@/routes/streaming/InteractiveStreamView";
import { BrowserSessionConsole } from "@/routes/browserSessions/BrowserSessionConsole";
import {
  STREAM_ERROR_DIAGNOSTIC,
  StreamStatusPanel,
  type StreamDiagnostic,
} from "@/routes/streaming/StreamDiagnostics";
import {
  STREAM_ABNORMAL_CLOSE_CODE,
  STREAM_STALE_FRAME_AFTER_ATTEMPTS,
  diagnosticForReconnectExhausted,
  diagnosticForStreamEnded,
  isStreamStatusOnlyMessage,
  isTerminalStreamStatus,
  reconnectHint,
  shouldReconnectStream,
  streamReconnectDelayMs,
} from "@/routes/streaming/streamLifecycle";
import type {
  StreamState,
  StreamStateChangeHandler,
} from "@/routes/streaming/streamState";
import {
  WORKFLOW_RUN_STREAM_SUBJECT,
  connectedDiagnostic,
  diagnosticForStatus,
  startingDiagnostic,
  isWorkflowRunFinalStatus,
} from "./WorkflowRunStream.utils";

type StreamMessage = {
  task_id?: string;
  workflow_run_id?: string;
  status: string;
  screenshot?: string;
  format?: string;
  viewport_width?: number;
  viewport_height?: number;
  url?: string;
};

function diagnosticForClose(event: CloseEvent): StreamDiagnostic {
  if (event.code === STREAM_ABNORMAL_CLOSE_CODE) {
    return {
      title: "The connection slipped away",
      detail: "The live view's WebSocket dropped without closing cleanly.",
      hint: "Check that the API server is running and reachable from the UI.",
    };
  }
  return {
    title: "The stream packed up and left",
    detail: `WebSocket closed with code ${event.code}${event.reason ? ` (${event.reason})` : ""}.`,
  };
}

interface Props {
  alwaysShowStream?: boolean;
  interactive?: boolean;
  showControlButtons?: boolean;
  // When set, stream this run instead of the URL's (studio shell).
  workflowRunId?: string;
  // Surfaces the live page URL each frame carries (studio header).
  onUrlChange?: (url: string) => void;
  onStreamStateChange?: StreamStateChangeHandler;
  // Studio centers the frame; legacy keeps the zoomable image.
  centered?: boolean;
  // Opt-in: the server still decides per org and role whether the console is available.
  showConsole?: boolean;
}

const wssBaseUrl = import.meta.env.VITE_WSS_BASE_URL;

function WorkflowRunStream({
  alwaysShowStream = false,
  interactive = false,
  showControlButtons = false,
  workflowRunId: workflowRunIdProp,
  onUrlChange,
  onStreamStateChange,
  centered,
  showConsole = false,
}: Props = {}) {
  // Held in a ref so a new callback identity doesn't reconnect the socket.
  const onUrlChangeRef = useRef(onUrlChange);
  onUrlChangeRef.current = onUrlChange;
  const urlWorkflowRunId = useFirstParam("workflowRunId", "runId");
  const workflowRunId = workflowRunIdProp ?? urlWorkflowRunId;
  const { data: workflowRun } = useWorkflowRunWithWorkflowQuery(
    workflowRunIdProp ? { workflowRunId: workflowRunIdProp } : undefined,
  );
  const desktopMachinesEnabled = useFeatureFlag(DESKTOP_MACHINES_FLAG) === true;
  const computer =
    desktopMachinesEnabled &&
    hasComputerUseBlock(
      workflowRun?.workflow?.workflow_definition?.blocks ?? [],
    );
  // Held in a ref so the run loading after the socket opened doesn't reconnect it.
  const computerRef = useRef(computer);
  computerRef.current = computer;
  const [clientId] = useState(generateClientId);
  const [streamImgSrc, setStreamImgSrc] = useState<string>("");
  const [streamFormat, setStreamFormat] = useState<string>("png");
  const [viewportWidth, setViewportWidth] = useState(1280);
  const [viewportHeight, setViewportHeight] = useState(720);
  const [diagnostic, setDiagnostic] = useState<StreamDiagnostic>(() =>
    startingDiagnostic(computer),
  );
  // The run can load after the first messages show, and only its blocks say that it uses a computer.
  useEffect(() => {
    setDiagnostic((shown) => {
      const make = [startingDiagnostic, connectedDiagnostic].find((of) => {
        const other = of(!computer);
        return shown.title === other.title && shown.detail === other.detail;
      });
      return make ? make(computer) : shown;
    });
  }, [computer]);
  const [isStopped, setIsStopped] = useState(false);
  const showStream =
    alwaysShowStream || (workflowRun && statusIsNotFinalized(workflowRun));
  const credentialGetter = useCredentialGetter();
  const logging = useLogging();
  const workflow = workflowRun?.workflow;
  const workflowPermanentId = workflow?.workflow_permanent_id;
  const browserSessionId = workflowRun?.browser_session_id ?? null;
  const browserSessionIdRef = useRef(browserSessionId);
  browserSessionIdRef.current = browserSessionId;
  const queryClient = useQueryClient();

  const socketRef = useRef<WebSocket | null>(null);
  const hasFrameRef = useRef(false);
  const reconnectAttemptsRef = useRef(0);
  const streamFinishedRef = useRef(false);
  const parseFailureLoggedRef = useRef(false);
  const parseFailureRunIdRef = useRef<string | undefined>(undefined);
  const reconnectTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  // Why the stream stopped, when the server told us before closing. Survives into
  // the close handler so a reconnect notice augments that reason instead of
  // replacing it with a generic "closed with code 1000".
  const streamEndedDiagnosticRef = useRef<StreamDiagnostic | null>(null);

  const [consoleOpen, setConsoleOpen] = useState(false);
  const wasConsoleOpenRef = useRef(false);

  const handleToggleConsole = useCallback(() => {
    setConsoleOpen((wasOpen) => !wasOpen);
  }, []);

  const controllable = interactive || showControlButtons;

  const inputWsUrl =
    controllable && workflowRunId
      ? `${wssBaseUrl}/stream/cdp_input/workflow_run/${workflowRunId}`
      : null;

  const {
    userIsControlling,
    setUserIsControlling,
    inputReady,
    inputOutage,
    containerRef,
    handlers,
    consoleAvailable,
    evaluateExpression,
    selectPopup,
  } = useCdpInput({
    clientId,
    inputWsUrl,
    interactive: controllable,
    pictureShown: streamImgSrc.length > 0,
    viewportWidth,
    viewportHeight,
    onToggleConsole: showConsole ? handleToggleConsole : undefined,
  });

  useEffect(() => {
    if (!consoleAvailable || !showConsole) {
      setConsoleOpen(false);
    }
  }, [consoleAvailable, showConsole]);

  useEffect(() => {
    const wasOpen = wasConsoleOpenRef.current;
    wasConsoleOpenRef.current = consoleOpen;
    if (wasOpen && !consoleOpen && userIsControlling) {
      containerRef.current?.focus();
    }
  }, [consoleOpen, userIsControlling, containerRef]);

  useEffect(() => {
    if (!showStream) {
      return;
    }
    setDiagnostic(startingDiagnostic(computerRef.current));
    setIsStopped(false);
    hasFrameRef.current = false;
    reconnectAttemptsRef.current = 0;
    streamFinishedRef.current = false;
    if (parseFailureRunIdRef.current !== workflowRunId) {
      parseFailureRunIdRef.current = workflowRunId;
      parseFailureLoggedRef.current = false;
    }
    streamEndedDiagnosticRef.current = null;
    let cancelled = false;

    const clearReconnectTimer = () => {
      if (reconnectTimerRef.current) {
        clearTimeout(reconnectTimerRef.current);
        reconnectTimerRef.current = null;
      }
    };

    async function run() {
      const protocols = await getWebSocketProtocols(credentialGetter).catch(
        (error) => {
          console.error("Failed to get stream credentials", error);
          return [];
        },
      );
      if (cancelled) {
        return;
      }
      // A missing token can be temporary. Connecting without it ends the stream for good.
      if (!hasWebSocketCredential(protocols)) {
        retryOrGiveUp(STREAM_ERROR_DIAGNOSTIC);
        return;
      }

      socketRef.current?.close();
      const socket = new WebSocket(
        `${wssBaseUrl}/stream/workflow_runs/${workflowRunId}`,
        protocols,
      );
      socketRef.current = socket;

      const isCurrentSocket = () => !cancelled && socketRef.current === socket;

      socket.addEventListener("open", () => {
        if (!isCurrentSocket()) {
          return;
        }
        setDiagnostic(connectedDiagnostic(computerRef.current));
      });

      socket.addEventListener("message", (event) => {
        if (!isCurrentSocket()) {
          return;
        }
        try {
          const message: StreamMessage = JSON.parse(event.data);
          if (message.screenshot) {
            hasFrameRef.current = true;
            reconnectAttemptsRef.current = 0;
            streamEndedDiagnosticRef.current = null;
            setStreamImgSrc(message.screenshot);
          }
          if (message.format) {
            setStreamFormat(message.format);
          }
          if (message.viewport_width) {
            setViewportWidth(message.viewport_width);
          }
          if (message.viewport_height) {
            setViewportHeight(message.viewport_height);
          }
          if (message.url) {
            onUrlChangeRef.current?.(message.url);
          }
          const isTerminal = isTerminalStreamStatus(message.status);
          // A bare status frame is the server signing off. After frames have flowed
          // that ends the live view even when the status itself is non-terminal --
          // the run outlives the screencast, and rendering its last frame as
          // current is what left viewers staring at a dead browser (SKY-14617).
          const streamEnded =
            isTerminal ||
            (hasFrameRef.current && isStreamStatusOnlyMessage(message));
          if (message.status && (isTerminal || !message.screenshot)) {
            const endedDiagnostic =
              streamEnded && !isTerminal
                ? diagnosticForStreamEnded({
                    status: message.status,
                    subject: WORKFLOW_RUN_STREAM_SUBJECT,
                  })
                : diagnosticForStatus(message.status, computerRef.current);
            streamEndedDiagnosticRef.current = streamEnded
              ? endedDiagnostic
              : null;
            setDiagnostic(endedDiagnostic);
          }
          if (streamEnded) {
            // Drop the last frame: keeping it leaves a dead, still-interactive
            // screenshot covering the status panel.
            hasFrameRef.current = false;
            setStreamImgSrc("");
            // Only a terminal status forecloses reconnecting; a live run whose
            // screencast ended is exactly the case worth redialling.
            if (isTerminal) {
              streamFinishedRef.current = true;
              setIsStopped(true);
            }
            socket.close();
          }
          // A stream-level status such as `timeout` says nothing about the run, so
          // only a genuinely final one refreshes the run's own queries.
          if (isWorkflowRunFinalStatus(message.status)) {
            queryClient.invalidateQueries({
              queryKey: ["workflowRuns"],
            });
            queryClient.invalidateQueries({
              queryKey: ["workflowRun", workflowRunId],
            });
            queryClient.invalidateQueries({
              queryKey: ["taskWorkflowRun", workflowRunId],
            });
            queryClient.invalidateQueries({
              queryKey: ["workflowTasks", workflowRunId],
            });
            queryClient.invalidateQueries({
              queryKey: ["runs"],
            });
          }
        } catch (e) {
          console.error("Failed to parse message", e);
          if (!parseFailureLoggedRef.current) {
            parseFailureLoggedRef.current = true;
            logging.warn("Stream message parse failed", {
              stream: "run",
              browser_session_id: browserSessionIdRef.current,
              workflow_run_id: workflowRunId,
            });
          }
          // The backend only sends non-JSON text to reject credentials, and
          // retrying that would just burn the reconnect budget in silence.
          streamFinishedRef.current = true;
          hasFrameRef.current = false;
          setStreamImgSrc("");
          setIsStopped(true);
          setDiagnostic({
            title: "The stream said something funny",
            detail: "The stream sent a message the UI couldn't parse.",
          });
        }
      });

      socket.addEventListener("error", () => {
        if (!isCurrentSocket()) {
          return;
        }
        setDiagnostic(STREAM_ERROR_DIAGNOSTIC);
      });

      socket.addEventListener("close", (event) => {
        if (socketRef.current !== socket) {
          return;
        }
        socketRef.current = null;

        // Prefer the reason the server gave over "the socket closed": after a clean
        // close those are the same event, and only the former says anything useful.
        retryOrGiveUp(
          streamEndedDiagnosticRef.current ?? diagnosticForClose(event),
        );
      });

      function retryOrGiveUp(closeDiagnostic: StreamDiagnostic) {
        if (!cancelled && !hasFrameRef.current && !streamFinishedRef.current) {
          setDiagnostic(closeDiagnostic);
        }
        const canReconnect =
          !cancelled &&
          shouldReconnectStream({
            streamFinished: streamFinishedRef.current,
            reconnectAttempts: reconnectAttemptsRef.current,
          });

        if (canReconnect) {
          const delayMs = streamReconnectDelayMs(reconnectAttemptsRef.current);
          reconnectAttemptsRef.current += 1;
          if (
            hasFrameRef.current &&
            reconnectAttemptsRef.current > STREAM_STALE_FRAME_AFTER_ATTEMPTS
          ) {
            hasFrameRef.current = false;
            setStreamImgSrc("");
          }
          if (!hasFrameRef.current) {
            setDiagnostic({
              ...closeDiagnostic,
              hint: reconnectHint(reconnectAttemptsRef.current),
            });
          }
          clearReconnectTimer();
          reconnectTimerRef.current = setTimeout(() => {
            reconnectTimerRef.current = null;
            void run();
          }, delayMs);
        } else if (!cancelled && !streamFinishedRef.current) {
          // Out of retries with nothing live behind the last frame: say so instead
          // of leaving that frame up as if it were current.
          hasFrameRef.current = false;
          setStreamImgSrc("");
          setIsStopped(true);
          setDiagnostic(
            diagnosticForReconnectExhausted(WORKFLOW_RUN_STREAM_SUBJECT),
          );
          logging.warn("Stream gave up", {
            stream: "run",
            browser_session_id: browserSessionIdRef.current,
            workflow_run_id: workflowRunId,
            reason: "reconnect_exhausted",
            reconnect_attempts: reconnectAttemptsRef.current,
          });
        }
      }
    }
    void run();

    return () => {
      cancelled = true;
      clearReconnectTimer();
      const socket = socketRef.current;
      if (socket) {
        socketRef.current = null;
        socket.close();
      }
    };
  }, [
    credentialGetter,
    workflowRunId,
    showStream,
    queryClient,
    workflowPermanentId,
    logging,
  ]);

  const isRunningOrPaused =
    workflowRun?.status === Status.Running ||
    workflowRun?.status === Status.Paused;
  const hasStream =
    (isRunningOrPaused || alwaysShowStream) && streamImgSrc.length > 0;
  const runFinalized = !!workflowRun && !statusIsNotFinalized(workflowRun);
  const streamState: StreamState = hasStream
    ? "live"
    : isStopped || runFinalized
      ? "stopped"
      : "connecting";

  useEffect(() => {
    onStreamStateChange?.(streamState, null);
  }, [streamState, onStreamStateChange]);

  useEffect(() => {
    return () => {
      onStreamStateChange?.("connecting", null);
    };
  }, [onStreamStateChange]);

  if (workflowRun?.status === Status.Created) {
    return (
      <div className="flex h-full w-full flex-col items-center justify-center gap-8 rounded-md bg-slate-elevation1 py-8 text-lg">
        <span>Agent has been created.</span>
        <span>Stream will start when the agent is running.</span>
      </div>
    );
  }
  if (workflowRun?.status === Status.Queued) {
    return (
      <div className="flex h-full w-full flex-col items-center justify-center gap-8 rounded-md bg-slate-elevation1 py-8 text-lg">
        <span>Your agent run is queued.</span>
        <span>Stream will start when the agent is running.</span>
      </div>
    );
  }

  if (isRunningOrPaused && streamImgSrc.length === 0) {
    return <StreamStatusPanel diagnostic={diagnostic} />;
  }

  if (hasStream) {
    const streamView = (
      <InteractiveStreamView
        streamImgSrc={streamImgSrc}
        streamFormat={streamFormat}
        interactive={controllable}
        userIsControlling={userIsControlling}
        setUserIsControlling={setUserIsControlling}
        inputReady={inputReady}
        inputOutage={showControlButtons ? inputOutage : null}
        containerRef={containerRef}
        showControlButtons={showControlButtons}
        handlers={handlers}
        centered={centered}
        selectPopup={selectPopup}
      />
    );
    if (!showConsole) {
      return streamView;
    }
    return (
      <div className="flex h-full w-full flex-col">
        <div className="min-h-0 w-full flex-1">{streamView}</div>
        {consoleAvailable && (
          <BrowserSessionConsole
            canRun={userIsControlling}
            onEvaluate={evaluateExpression}
            open={consoleOpen}
            onOpenChange={setConsoleOpen}
          />
        )}
      </div>
    );
  }

  if (alwaysShowStream) {
    return <StreamStatusPanel diagnostic={diagnostic} />;
  }

  return null;
}

export { WorkflowRunStream };
