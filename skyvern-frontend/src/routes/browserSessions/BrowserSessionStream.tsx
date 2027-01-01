import { useCallback, useEffect, useRef, useState } from "react";
import { useCredentialGetter } from "@/hooks/useCredentialGetter";
import { useLogging } from "@/hooks/useLogging";
import {
  newWssBaseUrl,
  getWebSocketProtocols,
  hasWebSocketCredential,
} from "@/util/env";
import { useCdpInput } from "@/routes/streaming/useCdpInput";
import { generateClientId } from "@/routes/streaming/webSocketParams";
import {
  useRecordingMessageChannel,
  writeCopiedText,
  type Command,
} from "@/routes/streaming/useRecordingMessageChannel";
import { toast } from "@/components/ui/use-toast";
import { InteractiveStreamView } from "@/routes/streaming/InteractiveStreamView";
import { BrowserSessionConsole } from "./BrowserSessionConsole";
import {
  useDemonstrationControl,
  useManualSignInControl,
} from "@/store/useManualSignInStore";
import { DemonstrationHintCard } from "@/routes/streaming/DemonstrationHintCard";
import { DemonstrationIdlePrompt } from "@/routes/streaming/DemonstrationIdlePrompt";
import {
  toastClipboardReadFailed,
  toastNothingToPaste,
  usePastedNotice,
} from "@/routes/streaming/pasteFeedback";
import {
  markCommit,
  markLoad,
  markMessage,
  startDebugReport,
} from "@/routes/streaming/streamStats";
import {
  STREAM_ERROR_DIAGNOSTIC,
  STREAM_STARTING_DIAGNOSTIC,
  StreamStatusPanel,
  type StreamDiagnostic,
} from "@/routes/streaming/StreamDiagnostics";
import {
  BROWSER_SESSION_STREAM_SUBJECT,
  diagnosticForStatus,
} from "./BrowserSessionStream.utils";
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
import { useSettingsStore } from "@/store/SettingsStore";
import { useRecordingLauncherStore } from "@/store/useRecordingLauncherStore";

type StreamMessage = {
  browser_session_id?: string;
  status: string;
  screenshot?: string;
  format?: string;
  viewport_width?: number;
  viewport_height?: number;
  url?: string;
};

// Mirrors MAX_CLIPBOARD_PASTE_BYTES in skyvern/forge/sdk/routes/streaming/payload_limits.py.
const MAX_CLIPBOARD_PASTE_BYTES = 1024 * 1024;
const DEMONSTRATION_START_URL_HINT_TITLE = "Start with a URL";
const DEMONSTRATION_START_URL_HINT =
  "Get started by adding the starting URL here and pressing enter.";

function diagnosticForClose(event: CloseEvent): StreamDiagnostic {
  if (event.code === STREAM_ABNORMAL_CLOSE_CODE) {
    return {
      title: "The connection slipped away",
      detail: "The browser stream WebSocket dropped without closing cleanly.",
      hint: "Check that the API server is running and reachable from the UI.",
    };
  }
  return {
    title: "The stream packed up and left",
    detail: `WebSocket closed with code ${event.code}${event.reason ? ` (${event.reason})` : ""}.`,
  };
}

interface Props {
  browserSessionId: string;
  placeholder?: React.ReactNode;
  autoControl?: boolean;
  initialUrl?: string;
  // The browser had a website before this view opened.
  visited?: boolean;
  onSocketClose?: () => void;
  interactive?: boolean;
  showControlButtons?: boolean;
  centered?: boolean;
  onReadyChange?: (isReady: boolean, browserSessionId: string | null) => void;
  onStreamStateChange?: StreamStateChangeHandler;
  // Whether the stream is redialling after a lost connection, with no frame to show yet.
  onReconnectingChange?: (reconnecting: boolean) => void;
  onUrlChange?: (url: string) => void;
  onActivity?: () => void;
  // Opt-in: turns the read-only URL bar into a navigable input. Only the
  // hosted-browser-session live view passes this today (SKY-13683) -- the
  // workflow studio/editor callers of this component leave it unset and keep
  // today's read-only display.
  enableUrlInput?: boolean;
  // Passing this hands the window frame to the caller (see InteractiveStreamView).
  onFrameWidthChange?: (width: number | null) => void;
  // Opt-in: the server still decides per org and role whether the console is available.
  showConsole?: boolean;
  // Embed tokens are rejected on the message channel, so clipboard stays on the CDP input socket.
  disableMessageChannel?: boolean;
}

function BrowserSessionStream({
  browserSessionId,
  placeholder,
  autoControl = false,
  initialUrl,
  visited = false,
  onSocketClose,
  interactive = false,
  showControlButtons = false,
  centered = false,
  onReadyChange,
  onStreamStateChange,
  onReconnectingChange,
  onUrlChange,
  onActivity,
  enableUrlInput = false,
  onFrameWidthChange,
  showConsole = false,
  disableMessageChannel = false,
}: Props) {
  const [clientId] = useState(generateClientId);
  const [streamImgSrc, setStreamImgSrc] = useState<string>("");
  const [streamImgToken, setStreamImgToken] = useState<number>(0);
  const [streamFormat, setStreamFormat] = useState<string>("png");
  const [viewportWidth, setViewportWidth] = useState(1280);
  const [viewportHeight, setViewportHeight] = useState(720);
  const [currentUrl, setCurrentUrl] = useState("");
  const [diagnostic, setDiagnostic] = useState<StreamDiagnostic>(
    STREAM_STARTING_DIAGNOSTIC,
  );
  const [isStopped, setIsStopped] = useState(false);
  // A socket closed after this session had shown a frame; cleared once a new frame is on screen, or by a stop.
  const [lostConnection, setLostConnection] = useState(false);
  const credentialGetter = useCredentialGetter();
  const logging = useLogging();
  const settingsStore = useSettingsStore();
  const demonstrating = useRecordingLauncherStore(
    (state) => state.demonstrationBrowserSessionId === browserSessionId,
  );
  const recordingDemonstration = useRecordingLauncherStore(
    (state) =>
      state.demonstrationRecordingBrowserSessionId === browserSessionId,
  );
  const navigateDemonstration = useRecordingLauncherStore(
    (state) => state.navigateDemonstration,
  );
  // Dismissing the starting-URL hint lasts for the demonstration it was shown in.
  const [startUrlHintDismissed, setStartUrlHintDismissed] = useState(false);
  useEffect(() => {
    if (!recordingDemonstration) setStartUrlHintDismissed(false);
  }, [recordingDemonstration]);

  const socketRef = useRef<WebSocket | null>(null);
  const streamImgSrcRef = useRef("");
  const onActivityRef = useRef(onActivity);
  const hasFrameRef = useRef(false);
  const shownFrameRef = useRef(false);
  const lostConnectionRef = useRef(false);
  // The frame on screen when the last socket closed; reaching it is no sign the connection is back.
  const closedAtTokenRef = useRef(-1);
  const pendingFrameRef = useRef<{
    token: number;
    screenshot: string;
    message: StreamMessage;
  } | null>(null);
  const rafRef = useRef<number | null>(null);
  const lastCommittedTokenRef = useRef<number>(0);
  const reconnectAttemptsRef = useRef(0);
  const streamFinishedRef = useRef(false);
  const parseFailureLoggedRef = useRef(false);
  const reconnectTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const recordingReconnectTimerRef = useRef<ReturnType<
    typeof setTimeout
  > | null>(null);
  const recordingChannelDisconnectedRef = useRef(false);
  const [recordingReconnectTrigger, setRecordingReconnectTrigger] = useState(0);
  // Why the stream stopped, when the server told us before closing. Survives into
  // the close handler so a reconnect notice augments that reason instead of
  // replacing it with a generic "closed with code 1000".
  const streamEndedDiagnosticRef = useRef<StreamDiagnostic | null>(null);
  const keepMessageChannelAliveRef = useRef(false);
  // Clipboard callbacks go to useCdpInput before the message channel exists (the
  // channel opens on its userIsControlling), so they reach the channel through this.
  const sendMessageCommandRef = useRef<(command: Command) => boolean>(
    () => false,
  );
  const [pastedCharacters, showPasted] = usePastedNotice();

  const scheduleRecordingReconnect = useCallback(() => {
    if (recordingReconnectTimerRef.current) {
      return;
    }
    recordingReconnectTimerRef.current = setTimeout(() => {
      recordingReconnectTimerRef.current = null;
      if (keepMessageChannelAliveRef.current) {
        setRecordingReconnectTrigger((trigger) => trigger + 1);
      }
    }, 1000);
  }, []);

  const handleRecordingConnectionChange = useCallback(
    (connected: boolean, event?: CloseEvent) => {
      if (connected) {
        recordingChannelDisconnectedRef.current = false;
        if (recordingReconnectTimerRef.current) {
          clearTimeout(recordingReconnectTimerRef.current);
          recordingReconnectTimerRef.current = null;
        }
        return;
      }
      if (!event) {
        return;
      }
      recordingChannelDisconnectedRef.current = true;
      if (keepMessageChannelAliveRef.current) {
        scheduleRecordingReconnect();
      }
    },
    [scheduleRecordingReconnect],
  );

  useEffect(() => {
    return () => {
      if (recordingReconnectTimerRef.current) {
        clearTimeout(recordingReconnectTimerRef.current);
      }
    };
  }, []);

  const sendClipboardCommand = useCallback(
    (command: Command, failureTitle: string) => {
      const sent = sendMessageCommandRef.current(command);
      if (!sent) {
        toast({
          variant: "destructive",
          title: failureTitle,
          description:
            "Still connecting to the browser. Try again in a moment.",
        });
      }
      return sent;
    },
    [],
  );

  // Clipboard goes over the already-open CDP input socket: the message channel attaches a fresh
  // CDP connection per request, which takes seconds. It stays as the fallback while that socket reconnects.
  const cdpClipboardRef = useRef<{
    insertText: (text: string) => boolean;
    copySelection: () => boolean;
  } | null>(null);

  const onClipboardPaste = useCallback(
    (text: string) => {
      if (!text) {
        toastNothingToPaste();
        return;
      }
      // Checked here too so an oversized paste never flashes a success notice
      // before the backend's rejection arrives.
      if (new TextEncoder().encode(text).length > MAX_CLIPBOARD_PASTE_BYTES) {
        toast({
          variant: "destructive",
          title: "Paste failed",
          description: "Your clipboard text is over 1 MB, too large to paste.",
        });
        return;
      }
      if (
        !cdpClipboardRef.current?.insertText(text) &&
        !sendClipboardCommand({ kind: "clipboard-paste", text }, "Paste failed")
      ) {
        return;
      }
      showPasted(text);
    },
    [sendClipboardCommand, showPasted],
  );
  const onClipboardCopy = useCallback(() => {
    if (!cdpClipboardRef.current?.copySelection()) {
      sendClipboardCommand({ kind: "clipboard-copy" }, "Copy failed");
    }
  }, [sendClipboardCommand]);
  const onPasteFailed = useCallback(() => {
    toast({
      variant: "destructive",
      title: "Paste failed",
      description: "Failed to paste into browser.",
    });
  }, []);
  const onCopiedText = useCallback((text: string | null) => {
    if (text === null) {
      toast({
        variant: "destructive",
        title: "Copy failed",
        description: "Failed to copy selected text.",
      });
      return;
    }
    writeCopiedText(text);
  }, []);

  const [consoleOpen, setConsoleOpen] = useState(false);
  const wasConsoleOpenRef = useRef(false);

  const handleToggleConsole = useCallback(() => {
    setConsoleOpen((wasOpen) => !wasOpen);
  }, []);

  // The CDP input socket must be wired whenever the stream can be controlled,
  // whether by default interaction or via the take-control button.
  const controllable = autoControl || interactive || showControlButtons;
  const onSocketCloseRef = useRef(onSocketClose);
  onSocketCloseRef.current = onSocketClose;

  // Once the picture has ended for good, a new input connection has nothing to control.
  const inputWsUrl =
    controllable && !isStopped
      ? `${newWssBaseUrl}/stream/cdp_input/browser_session/${browserSessionId}`
      : null;

  const {
    userIsControlling,
    setUserIsControlling,
    inputReady,
    inputOutage,
    containerRef,
    handlers,
    navigate,
    historyNavigate,
    navigateError,
    isNavigating,
    pasteClipboard,
    insertText,
    copySelection,
    consoleAvailable,
    evaluateExpression,
    selectPopup,
  } = useCdpInput({
    autoControl,
    onSocketClose,
    clientId,
    inputWsUrl,
    interactive: controllable,
    pictureShown: streamImgSrc.length > 0,
    viewportWidth,
    viewportHeight,
    onClipboardPaste: controllable ? onClipboardPaste : undefined,
    onClipboardPasteError: toastClipboardReadFailed,
    onClipboardCopy: controllable ? onClipboardCopy : undefined,
    onCopiedText,
    onPasteFailed,
    forwardCopyShortcut: true,
    onToggleConsole:
      showConsole && !demonstrating ? handleToggleConsole : undefined,
  });
  cdpClipboardRef.current = { insertText, copySelection };

  const noWebsite = currentUrl === "" || currentUrl === "about:blank";
  // A popup can stay on about:blank and still hold a page, so only the first website counts.
  const hadWebsite = useRef(visited);
  if (!noWebsite) hadWebsite.current = true;

  const openedInitialUrl = useRef(false);
  useEffect(() => {
    if (initialUrl && userIsControlling && !openedInitialUrl.current) {
      openedInitialUrl.current = true;
      navigate(initialUrl);
    }
  }, [initialUrl, navigate, userIsControlling]);

  useEffect(() => {
    if (!consoleAvailable || !showConsole || demonstrating) {
      setConsoleOpen(false);
    }
  }, [consoleAvailable, showConsole, demonstrating]);

  useEffect(() => {
    const wasOpen = wasConsoleOpenRef.current;
    wasConsoleOpenRef.current = consoleOpen;
    if (wasOpen && !consoleOpen && userIsControlling) {
      containerRef.current?.focus();
    }
  }, [consoleOpen, userIsControlling, containerRef]);
  useManualSignInControl(
    controllable ? browserSessionId : undefined,
    setUserIsControlling,
  );
  useDemonstrationControl(
    recordingDemonstration,
    controllable,
    setUserIsControlling,
    inputReady,
  );
  const keepMessageChannelAlive = userIsControlling && !disableMessageChannel;
  keepMessageChannelAliveRef.current = keepMessageChannelAlive;

  // The channel is open only while the user is in control, so pasting works
  // without holding a socket per passive viewer.
  const messageChannelEnabled = keepMessageChannelAlive;
  const { isMessageConnected, sendCommand: sendMessageCommand } =
    useRecordingMessageChannel({
      clientId,
      browserSessionId,
      enabled: messageChannelEnabled,
      reconnectTrigger: recordingReconnectTrigger,
      onConnectionChange: handleRecordingConnectionChange,
    });
  sendMessageCommandRef.current = sendMessageCommand;

  useEffect(() => {
    if (!messageChannelEnabled) {
      // A drop from a closed channel must not trigger a reconnect of the next one.
      recordingChannelDisconnectedRef.current = false;
    } else if (
      keepMessageChannelAlive &&
      !isMessageConnected &&
      recordingChannelDisconnectedRef.current
    ) {
      scheduleRecordingReconnect();
    }
  }, [
    keepMessageChannelAlive,
    isMessageConnected,
    messageChannelEnabled,
    scheduleRecordingReconnect,
  ]);

  useEffect(() => {
    onActivityRef.current = onActivity;
  }, [onActivity]);

  useEffect(() => startDebugReport(), []);

  useEffect(() => {
    let cancelled = false;
    streamImgSrcRef.current = "";
    setStreamImgSrc("");
    setStreamFormat("png");
    setViewportWidth(1280);
    setViewportHeight(720);
    setCurrentUrl("");
    setDiagnostic(STREAM_STARTING_DIAGNOSTIC);
    setIsStopped(false);
    hasFrameRef.current = false;
    shownFrameRef.current = false;
    lostConnectionRef.current = false;
    setLostConnection(false);
    reconnectAttemptsRef.current = 0;
    streamFinishedRef.current = false;
    parseFailureLoggedRef.current = false;
    streamEndedDiagnosticRef.current = null;

    const clearReconnectTimer = () => {
      if (reconnectTimerRef.current) {
        clearTimeout(reconnectTimerRef.current);
        reconnectTimerRef.current = null;
      }
    };

    const clearPendingFrame = () => {
      if (rafRef.current !== null) {
        cancelAnimationFrame(rafRef.current);
        rafRef.current = null;
      }
      pendingFrameRef.current = null;
    };

    async function connect() {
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

      // An API server from before live view became CDP-only screencasts a first-party session only when asked to,
      // so the UI keeps asking until every deployment it may talk to has upgraded.
      const url = `${newWssBaseUrl}/stream/browser_sessions/${browserSessionId}?force_cdp=true`;

      socketRef.current?.close();
      const socket = new WebSocket(url, protocols);
      socketRef.current = socket;

      const isCurrentSocket = () => !cancelled && socketRef.current === socket;

      socket.addEventListener("open", () => {
        if (!isCurrentSocket()) {
          return;
        }
        setDiagnostic({
          title: "Hooked up to the stream",
          detail: "Just waiting for the backend to hand us a browser.",
          pending: true,
        });
      });

      socket.addEventListener("message", (event) => {
        if (!isCurrentSocket()) {
          return;
        }
        try {
          const message: StreamMessage = JSON.parse(event.data);
          if (
            message.browser_session_id !== undefined &&
            message.browser_session_id !== browserSessionId
          ) {
            return;
          }
          const hasActivity =
            Boolean(message.screenshot) || message.url !== undefined;
          // Presentation metadata is committed only with its pixels. Applying it
          // on receipt would pair the new viewport (which maps click coordinates)
          // with the previous screenshot.
          const applyMetadata = (m: StreamMessage) => {
            if (m.format) {
              setStreamFormat((prev) => (prev === m.format ? prev : m.format!));
            }
            if (m.viewport_width) {
              setViewportWidth((prev) =>
                prev === m.viewport_width ? prev : m.viewport_width!,
              );
            }
            if (m.viewport_height) {
              setViewportHeight((prev) =>
                prev === m.viewport_height ? prev : m.viewport_height!,
              );
            }
            if (m.url !== undefined) {
              setCurrentUrl((prev) => (prev === m.url ? prev : m.url!));
            }
          };
          if (message.screenshot) {
            hasFrameRef.current = true;
            shownFrameRef.current = true;
            reconnectAttemptsRef.current = 0;
            streamEndedDiagnosticRef.current = null;
            const token = markMessage();
            pendingFrameRef.current = {
              token,
              screenshot: message.screenshot,
              message,
            };
            if (rafRef.current === null) {
              rafRef.current = requestAnimationFrame(() => {
                rafRef.current = null;
                const pending = pendingFrameRef.current;
                if (!pending || !isCurrentSocket()) return;
                pendingFrameRef.current = null;
                lastCommittedTokenRef.current = pending.token;
                streamImgSrcRef.current = pending.screenshot;
                setStreamImgSrc(pending.screenshot);
                setStreamImgToken(pending.token);
                applyMetadata(pending.message);
                markCommit(pending.token);
              });
            }
          }
          if (hasActivity) {
            onActivityRef.current?.();
          }
          const isTerminal = isTerminalStreamStatus(message.status);
          // A bare status frame is the server signing off. After frames have flowed
          // that ends the live view even when the status itself is non-terminal --
          // the session outlives the screencast, and rendering its last frame as
          // current is what left viewers staring at a dead browser (SKY-14617).
          const statusOnly = isStreamStatusOnlyMessage(message);
          const streamEnded =
            isTerminal ||
            (hasFrameRef.current &&
              statusOnly &&
              message.status !== "unreachable");
          if (message.status && (isTerminal || !message.screenshot)) {
            const endedDiagnostic =
              streamEnded && !isTerminal
                ? diagnosticForStreamEnded({
                    status: message.status,
                    subject: BROWSER_SESSION_STREAM_SUBJECT,
                  })
                : diagnosticForStatus(message.status);
            streamEndedDiagnosticRef.current = streamEnded
              ? endedDiagnostic
              : null;
            setDiagnostic(endedDiagnostic);
          }
          if (streamEnded || statusOnly) {
            // Drop the last frame: keeping it leaves a dead, still-interactive
            // screenshot covering the status panel.
            clearPendingFrame();
            hasFrameRef.current = false;
            streamImgSrcRef.current = "";
            setStreamImgSrc("");
          }
          if (streamEnded) {
            // Only a terminal status forecloses reconnecting; a live session whose
            // screencast ended is exactly the case worth redialling.
            if (isTerminal) {
              streamFinishedRef.current = true;
              setIsStopped(true);
              lostConnectionRef.current = false;
              setLostConnection(false);
            }
            // Set with the frame drop: the close event lands a task later, and the header
            // would read "Starting browser…" until then.
            if (
              !isTerminal &&
              shownFrameRef.current &&
              !lostConnectionRef.current
            ) {
              lostConnectionRef.current = true;
              setLostConnection(true);
            }
            socket.close();
          }
        } catch (e) {
          console.error("Failed to parse message", e);
          if (!parseFailureLoggedRef.current) {
            parseFailureLoggedRef.current = true;
            logging.warn("Stream message parse failed", {
              stream: "cdp",
              browser_session_id: browserSessionId,
              workflow_run_id: null,
            });
          }
          // The backend only sends non-JSON text to reject credentials, and
          // retrying that would just burn the reconnect budget in silence.
          streamFinishedRef.current = true;
          clearPendingFrame();
          hasFrameRef.current = false;
          streamImgSrcRef.current = "";
          setStreamImgSrc("");
          setIsStopped(true);
          lostConnectionRef.current = false;
          setLostConnection(false);
          setDiagnostic({
            title: "The stream said something funny",
            detail: "The browser sent a message the UI couldn't parse.",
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
        clearPendingFrame();
        socketRef.current = null;
        closedAtTokenRef.current = lastCommittedTokenRef.current;
        if (shownFrameRef.current && !lostConnectionRef.current) {
          lostConnectionRef.current = true;
          setLostConnection(true);
        }

        onSocketCloseRef.current?.();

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
            streamImgSrcRef.current = "";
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
            void connect();
          }, delayMs);
        } else if (!cancelled && !streamFinishedRef.current) {
          // Out of retries with nothing live behind the last frame: say so instead
          // of leaving that frame up as if it were current.
          hasFrameRef.current = false;
          streamImgSrcRef.current = "";
          setStreamImgSrc("");
          setIsStopped(true);
          lostConnectionRef.current = false;
          setLostConnection(false);
          setDiagnostic(
            diagnosticForReconnectExhausted(BROWSER_SESSION_STREAM_SUBJECT),
          );
          logging.warn("Stream gave up", {
            stream: "cdp",
            browser_session_id: browserSessionId,
            workflow_run_id: null,
            reason: "reconnect_exhausted",
            reconnect_attempts: reconnectAttemptsRef.current,
          });
        }
      }
    }
    void connect();

    return () => {
      cancelled = true;
      clearReconnectTimer();
      clearPendingFrame();
      const socket = socketRef.current;
      if (socket) {
        socketRef.current = null;
        socket.close();
      }
    };
  }, [credentialGetter, browserSessionId, logging]);

  const isReady = streamImgSrc.length > 0;
  const streamState: StreamState = isReady
    ? "live"
    : isStopped
      ? "stopped"
      : "connecting";

  useEffect(() => {
    onUrlChange?.(currentUrl);
  }, [currentUrl, onUrlChange]);

  useEffect(() => {
    // browserSessionId intentionally not a dep: re-firing on prop change
    // before isReady resets would spuriously report (true, newSessionId).
    onReadyChange?.(isReady, isReady ? browserSessionId : null);
    // Zustand store setters are stable; omit browserSessionId from deps on purpose.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [isReady, onReadyChange]);

  useEffect(() => {
    return () => {
      onReadyChange?.(false, null);
    };
  }, [onReadyChange]);

  useEffect(() => {
    // Same reason as onReadyChange: browserSessionId is read, not a dep.
    onStreamStateChange?.(streamState, browserSessionId);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [streamState, onStreamStateChange]);

  useEffect(() => {
    return () => {
      onStreamStateChange?.("connecting", null);
    };
  }, [onStreamStateChange]);

  // Cleared on commit, not on the frame message: the frame paints a beat later, and
  // clearing first lets the header read "Starting browser…" in between.
  useEffect(() => {
    if (
      isReady &&
      lostConnectionRef.current &&
      streamImgToken !== closedAtTokenRef.current
    ) {
      lostConnectionRef.current = false;
      setLostConnection(false);
    }
  }, [isReady, streamImgToken]);

  // Redialling a connection that had shown frames, with none on screen now.
  const reconnecting = lostConnection && !isReady && !isStopped;
  useEffect(() => {
    onReconnectingChange?.(reconnecting);
  }, [reconnecting, onReconnectingChange]);

  useEffect(() => {
    return () => {
      onReconnectingChange?.(false);
    };
  }, [onReconnectingChange]);

  useEffect(() => {
    settingsStore.setIsUsingABrowser(isReady);
    settingsStore.setBrowserSessionId(isReady ? browserSessionId : null);
    // Zustand store setters are stable; only sync when stream readiness changes.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [isReady, browserSessionId]);

  const streamNavigate = demonstrating ? navigateDemonstration : navigate;
  const handleStreamNavigate = streamNavigate
    ? (url: string) => {
        setStartUrlHintDismissed(true);
        streamNavigate(url);
      }
    : undefined;
  const showStartUrlHint =
    enableUrlInput &&
    recordingDemonstration &&
    !startUrlHintDismissed &&
    noWebsite;
  if (isReady) {
    const streamView = (
      <InteractiveStreamView
        streamImgSrc={streamImgSrc}
        streamFormat={streamFormat}
        interactive={controllable}
        userIsControlling={userIsControlling}
        setUserIsControlling={setUserIsControlling}
        inputReady={inputReady}
        inputOutage={showControlButtons || autoControl ? inputOutage : null}
        containerRef={containerRef}
        showControlButtons={showControlButtons && !demonstrating}
        handlers={handlers}
        currentUrl={autoControl && noWebsite ? "" : currentUrl}
        urlPlaceholder={autoControl ? "Type a web address" : undefined}
        focusUrl={autoControl && !hadWebsite.current}
        centered={centered}
        onNavigate={enableUrlInput ? handleStreamNavigate : undefined}
        navigateError={
          enableUrlInput && !demonstrating ? navigateError : undefined
        }
        isNavigating={enableUrlInput && !demonstrating && isNavigating}
        onHistoryNavigate={
          enableUrlInput && !demonstrating ? historyNavigate : undefined
        }
        onFrameWidthChange={onFrameWidthChange}
        frameToken={streamImgToken}
        onFrameLoad={markLoad}
        onPasteClipboard={controllable ? pasteClipboard : undefined}
        pastedCharacters={pastedCharacters}
        selectPopup={selectPopup}
        urlHint={
          showStartUrlHint ? (
            <DemonstrationHintCard
              title={DEMONSTRATION_START_URL_HINT_TITLE}
              body={DEMONSTRATION_START_URL_HINT}
              onDismiss={() => setStartUrlHintDismissed(true)}
            />
          ) : undefined
        }
        overlay={
          <DemonstrationIdlePrompt browserSessionId={browserSessionId} />
        }
      />
    );
    if (!showConsole) {
      return streamView;
    }
    return (
      <div className="flex h-full w-full flex-col">
        <div className="min-h-0 w-full flex-1">{streamView}</div>
        {consoleAvailable && !demonstrating && (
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

  return placeholder ?? <StreamStatusPanel diagnostic={diagnostic} />;
}

export { BrowserSessionStream };
