import { useCallback, useEffect, useRef, useState } from "react";
import { useCredentialGetter } from "@/hooks/useCredentialGetter";
import { useLogging } from "@/hooks/useLogging";
import { copyText } from "@/util/copyText";
import { getWebSocketProtocols, hasWebSocketCredential } from "@/util/env";
import {
  heldButtonName,
  mouseButtonName,
  mouseButtonBit,
  mouseButtons,
  getModifiers,
  mapCoordinates,
  mapMouseCoordinates,
  virtualKeyCodeFor,
} from "./cdpInputUtils";
import { STREAM_POPUP_ATTRIBUTE } from "./SelectPopupList";
import { streamReconnectDelayMs } from "./streamLifecycle";

const FINAL_CLOSE_CODES = new Set([
  1000, // closed on purpose
  1002, // sign-in refused
  4403, // access denied or revoked
  4404, // session or run missing or closed by its owner
  4409, // the run is closing
]);
const MOUSE_MOVE_BUFFER_THRESHOLD = 64 * 1024;
const DRAG_DEAD_ZONE_PX = 3;
const NATIVE_PASTE_WAIT_MS = 250;
const LATE_NATIVE_PASTE_WINDOW_MS = 2_000;
// The server gives up after 35 s; this only covers a reply lost with the socket.
const CONSOLE_CLIENT_TIMEOUT_MS = 45_000;
// The server answers each navigation within about 35 s; this only covers an answer that never comes.
const NAVIGATION_SIGN_LIMIT_MS = 45_000;

export type InputOutage = "reconnecting" | "lost";

export type ConsoleStatus =
  | "ok"
  | "error"
  | "navigated"
  | "timeout"
  | "rejected"
  | "unavailable";

export interface ConsoleResult {
  status: ConsoleStatus;
  text: string;
  url?: string;
}

interface UseCdpInputOptions {
  clientId: string;
  inputWsUrl: string | null;
  interactive: boolean;
  // True while the view that holds containerRef is mounted.
  pictureShown: boolean;
  viewportWidth: number;
  viewportHeight: number;
  onClipboardPaste?: (text: string) => void;
  onClipboardPasteError?: () => void;
  onClipboardCopy?: () => void;
  // The remote selection for a copySelection request; null when it couldn't be read.
  onCopiedText?: (text: string | null) => void;
  onPasteFailed?: () => void;
  // Also deliver Cmd/Ctrl+C to the remote page, so apps with their own
  // selection model (canvas grids, editors) still copy there.
  forwardCopyShortcut?: boolean;
  onInput?: () => void;
  onToggleConsole?: () => void;
}

export interface SelectPopupOption {
  index: number;
  label: string;
  disabled: boolean;
  group: string | null;
}

// The remote page's open <select>; its rect is a fraction of the viewport so the
// stream view can place the list over whatever size the frame is drawn at.
export interface SelectPopup {
  options: SelectPopupOption[];
  selectedIndex: number;
  rect: { x: number; y: number; width: number; height: number };
  choose: (index: number) => void;
  dismiss: () => void;
}

interface UseCdpInputReturn {
  userIsControlling: boolean;
  setUserIsControlling: (v: boolean) => void;
  inputReady: boolean;
  inputOutage: InputOutage | null;
  containerRef: React.RefObject<HTMLDivElement>;
  handlers: {
    handleMouseDown: (e: React.MouseEvent<HTMLImageElement>) => void;
    handleMouseUp: (e: React.MouseEvent<HTMLImageElement>) => void;
    handleMouseMove: (e: React.MouseEvent<HTMLImageElement>) => void;
    handleKeyDown: (e: React.KeyboardEvent) => void;
    handleKeyUp: (e: React.KeyboardEvent) => void;
    handlePaste: (e: React.ClipboardEvent) => void;
  };
  navigate: (url: string) => void;
  historyNavigate: (action: HistoryAction) => void;
  navigateError: string | null;
  // True from a navigation the user sends until the server reports its end.
  isNavigating: boolean;
  pasteClipboard: () => void;
  // Both return false when the input socket isn't open or its server predates them.
  insertText: (text: string) => boolean;
  copySelection: () => boolean;
  consoleAvailable: boolean;
  evaluateExpression: (expression: string) => Promise<ConsoleResult>;
  selectPopup: SelectPopup | null;
}

export type HistoryAction = "back" | "forward" | "reload";

const HISTORY_EVENT_TYPES: Record<HistoryAction, string> = {
  back: "goBackEvent",
  forward: "goForwardEvent",
  reload: "reloadEvent",
};

const NAVIGATE_ERROR_MESSAGES: Record<string, string> = {
  blocked: "That destination isn't allowed.",
  invalid_url: "Enter a valid http(s) URL.",
};

function isShortcut(e: React.KeyboardEvent, key: string): boolean {
  return (e.metaKey || e.ctrlKey) && !e.altKey && e.key.toLowerCase() === key;
}

function editingCommandsFor(e: React.KeyboardEvent): string[] {
  if (isShortcut(e, "a")) {
    return ["selectAll"];
  }
  if (e.altKey && !e.metaKey && !e.ctrlKey) {
    if (e.key === "Enter") {
      return ["insertNewline"];
    }
    if (e.key === "ArrowLeft") {
      return [e.shiftKey ? "moveWordLeftAndModifySelection" : "moveWordLeft"];
    }
    if (e.key === "ArrowRight") {
      return [e.shiftKey ? "moveWordRightAndModifySelection" : "moveWordRight"];
    }
  }
  if (e.metaKey && !e.ctrlKey && !e.altKey) {
    if (e.key === "ArrowLeft") {
      return [
        e.shiftKey
          ? "moveToLeftEndOfLineAndModifySelection"
          : "moveToLeftEndOfLine",
      ];
    }
    if (e.key === "ArrowRight") {
      return [
        e.shiftKey
          ? "moveToRightEndOfLineAndModifySelection"
          : "moveToRightEndOfLine",
      ];
    }
  }
  if (!e.metaKey && !e.ctrlKey && !e.altKey) {
    if (e.key === "Backspace") return ["deleteBackward"];
    if (e.key === "Delete") return ["deleteForward"];
    if (e.key === "Enter") return ["insertNewline"];
  }
  return [];
}

function isEditableTarget(target: EventTarget | null) {
  return (
    target instanceof HTMLInputElement ||
    target instanceof HTMLTextAreaElement ||
    (target instanceof HTMLElement && target.isContentEditable)
  );
}

export function useCdpInput({
  clientId,
  inputWsUrl,
  interactive,
  pictureShown,
  viewportWidth,
  viewportHeight,
  onClipboardPaste,
  onClipboardPasteError,
  onClipboardCopy,
  onCopiedText,
  onPasteFailed,
  forwardCopyShortcut = false,
  onInput,
  onToggleConsole,
}: UseCdpInputOptions): UseCdpInputReturn {
  // Keep control through reconnects without carrying it to another browser.
  const [controlledUrl, setControlledUrl] = useState<string | null>(null);
  if (controlledUrl !== null && controlledUrl !== inputWsUrl) {
    setControlledUrl(null);
  }
  const controlTaken = controlledUrl !== null;
  const setUserIsControlling = useCallback(
    (taken: boolean) => setControlledUrl(taken ? inputWsUrl : null),
    [inputWsUrl],
  );
  const [inputReady, setInputReady] = useState(false);
  const [inputOutage, setInputOutage] = useState<InputOutage | null>(null);
  const userIsControlling = controlTaken && inputReady;
  const [navigateError, setNavigateError] = useState<string | null>(null);
  const [pendingNavigations, setPendingNavigations] = useState(0);
  const [consoleAvailable, setConsoleAvailable] = useState(false);
  const [selectPopupState, setSelectPopupState] = useState<Omit<
    SelectPopup,
    "choose" | "dismiss"
  > | null>(null);
  const selectPopupOpenRef = useRef(false);
  selectPopupOpenRef.current = selectPopupState !== null;
  // The press the remote page is still holding. Its release can land outside the frame (or on
  // the option list), and a press that only closed the list must not send a release at all.
  const pressRef = useRef<{
    x: number;
    y: number;
    button: string;
    forwarded: boolean;
    clientX: number;
    clientY: number;
    dragging: boolean;
  } | null>(null);
  const viewportSizeRef = useRef({
    width: viewportWidth,
    height: viewportHeight,
  });
  viewportSizeRef.current = { width: viewportWidth, height: viewportHeight };
  const pendingEvaluationsRef = useRef(
    new Map<string, (result: ConsoleResult) => void>(),
  );
  const consoleRequestCounterRef = useRef(0);
  const credentialGetter = useCredentialGetter();
  const logging = useLogging();

  const inputSocketRef = useRef<WebSocket | null>(null);
  const serverClipboardRef = useRef(false);
  const serverNavigateDoneRef = useRef(false);
  const containerRef = useRef<HTMLDivElement>(null);
  const inputReconnectTimerRef = useRef<ReturnType<typeof setTimeout> | null>(
    null,
  );
  const inputReconnectAttemptsRef = useRef(0);
  const parseFailureLoggedRef = useRef(false);
  const gaveUpLoggedRef = useRef(false);
  const inputEventCountRef = useRef(0);
  const wheelAccumulatorRef = useRef<{
    deltaX: number;
    deltaY: number;
    x: number;
    y: number;
    modifiers: number;
  } | null>(null);
  const wheelAnimationFrameRef = useRef<number | null>(null);
  const pendingMouseMoveRef = useRef<Record<string, unknown> | null>(null);
  const mouseMoveAnimationFrameRef = useRef<number | null>(null);
  const settlePendingEvaluations = (text: string) => {
    const pending = Array.from(pendingEvaluationsRef.current.values());
    pendingEvaluationsRef.current.clear();
    pending.forEach((resolve) => resolve({ status: "error", text }));
  };
  const cancelPendingMouseMove = () => {
    if (mouseMoveAnimationFrameRef.current !== null) {
      cancelAnimationFrame(mouseMoveAnimationFrameRef.current);
      mouseMoveAnimationFrameRef.current = null;
    }
    pendingMouseMoveRef.current = null;
  };
  const interceptedKeysRef = useRef(new Set<string>());
  const onClipboardPasteRef = useRef(onClipboardPaste);
  const onClipboardPasteErrorRef = useRef(onClipboardPasteError);
  const onClipboardCopyRef = useRef(onClipboardCopy);
  const onCopiedTextRef = useRef(onCopiedText);
  const onPasteFailedRef = useRef(onPasteFailed);
  const onInputRef = useRef(onInput);
  const onToggleConsoleRef = useRef(onToggleConsole);
  const consoleAvailableRef = useRef(consoleAvailable);
  onClipboardPasteRef.current = onClipboardPaste;
  onClipboardPasteErrorRef.current = onClipboardPasteError;
  onClipboardCopyRef.current = onClipboardCopy;
  onCopiedTextRef.current = onCopiedText;
  onPasteFailedRef.current = onPasteFailed;
  const forwardCopyShortcutRef = useRef(forwardCopyShortcut);
  forwardCopyShortcutRef.current = forwardCopyShortcut;
  onInputRef.current = onInput;
  onToggleConsoleRef.current = onToggleConsole;
  consoleAvailableRef.current = consoleAvailable;

  const pasteClipboard = useCallback(() => {
    if (!interactive || !userIsControlling || !onClipboardPasteRef.current) {
      return;
    }
    if (typeof navigator.clipboard?.readText !== "function") {
      onClipboardPasteErrorRef.current?.();
      return;
    }
    navigator.clipboard
      .readText()
      .then((text) => onClipboardPasteRef.current?.(text))
      .catch((error) => {
        console.error("Failed to read clipboard contents:", error);
        onClipboardPasteErrorRef.current?.();
      });
  }, [interactive, userIsControlling]);

  useEffect(() => {
    if (!interactive || !inputWsUrl) return;

    let hadInput = false;
    let stopped = false;
    inputReconnectAttemptsRef.current = 0;
    parseFailureLoggedRef.current = false;
    gaveUpLoggedRef.current = false;
    const streamTarget = inputWsUrl.match(
      /\/cdp_input\/(browser_session|workflow_run)\/([^?]+)/,
    );
    const targetType = streamTarget?.[1];
    const targetId = streamTarget?.[2]
      ? decodeURIComponent(streamTarget[2])
      : null;
    const browserSessionId = targetType === "browser_session" ? targetId : null;
    const workflowRunId = targetType === "workflow_run" ? targetId : null;

    function connectInputWs(protocols: string[]) {
      if (inputSocketRef.current) {
        inputSocketRef.current.close();
      }
      const ws = new WebSocket(
        `${inputWsUrl}?client_id=${clientId}`,
        protocols,
      );
      inputSocketRef.current = ws;

      ws.addEventListener("open", () => {
        if (inputSocketRef.current !== ws) return;
        console.log("[cdp-input] WebSocket connected");
      });
      ws.addEventListener("error", (e) => {
        console.error("[cdp-input] WebSocket error", e);
      });
      ws.addEventListener("message", (event) => {
        if (inputSocketRef.current !== ws) return;
        try {
          const msg = JSON.parse(event.data);
          if (msg.kind === "ready") {
            console.log("[cdp-input] Server ready");
            hadInput = true;
            setInputOutage(null);
            inputReconnectAttemptsRef.current = 0;
            serverClipboardRef.current = msg.clipboard === true;
            serverNavigateDoneRef.current = msg.navigateDone === true;
            setInputReady(true);
            setNavigateError(null);
            setPendingNavigations(0);
          }
          if (msg.kind === "console") {
            setConsoleAvailable(msg.available === true);
          }
          if (msg.kind === "evaluateResult" && typeof msg.id === "string") {
            const resolve = pendingEvaluationsRef.current.get(msg.id);
            if (resolve) {
              pendingEvaluationsRef.current.delete(msg.id);
              resolve({
                status: msg.status as ConsoleStatus,
                text: typeof msg.text === "string" ? msg.text : "",
                url: typeof msg.url === "string" ? msg.url : undefined,
              });
            }
          }
          if (msg.kind === "paste-failed") {
            onPasteFailedRef.current?.();
          }
          if (msg.kind === "copied-text") {
            const text =
              msg.failed !== true && typeof msg.text === "string"
                ? msg.text
                : null;
            if (onCopiedTextRef.current) {
              onCopiedTextRef.current(text);
            } else if (text) {
              void copyText(text).catch(() =>
                console.error("Failed to copy remote selection"),
              );
            }
          }
          if (
            msg.kind === "selectPopup" &&
            Array.isArray(msg.options) &&
            typeof msg.selectedIndex === "number" &&
            msg.rect
          ) {
            const { width, height } = viewportSizeRef.current;
            setSelectPopupState({
              options: msg.options,
              selectedIndex: msg.selectedIndex,
              rect: {
                x: msg.rect.x / width,
                y: msg.rect.y / height,
                width: msg.rect.width / width,
                height: msg.rect.height / height,
              },
            });
          }
          if (msg.kind === "navigate-error") {
            setNavigateError(
              NAVIGATE_ERROR_MESSAGES[msg.reason] ??
                "Couldn't navigate to that URL.",
            );
          }
          if (msg.kind === "navigate-done" || msg.kind === "navigate-error") {
            setPendingNavigations((count) => Math.max(0, count - 1));
          }
        } catch {
          if (!parseFailureLoggedRef.current) {
            parseFailureLoggedRef.current = true;
            logging.warn("Stream message parse failed", {
              stream: "cdp_input",
              browser_session_id: browserSessionId,
              workflow_run_id: workflowRunId,
            });
          }
        }
      });
      ws.addEventListener("close", (event) => {
        console.log("[cdp-input] WebSocket closed", event.code, event.reason);
        if (inputSocketRef.current !== ws) return;
        setInputReady(false);
        setSelectPopupState(null);
        serverClipboardRef.current = false;
        serverNavigateDoneRef.current = false;
        setConsoleAvailable(false);
        settlePendingEvaluations("The connection to the browser closed.");
        inputSocketRef.current = null;

        if (FINAL_CLOSE_CODES.has(event.code)) {
          setControlledUrl(null);
          // The picture itself says that the browser is gone, and a refresh does not bring it back.
          const browserGone = event.code === 4404 || event.code === 4409;
          setInputOutage(hadInput && !browserGone ? "lost" : null);
          return;
        }
        if (event.code === 4411) {
          // The server also sends 4411 when it refuses control. Retaking it
          // could loop because ready resets the retry count.
          setControlledUrl(null);
        }
        scheduleReconnect();
      });
    }

    function scheduleReconnect() {
      if (inputReconnectAttemptsRef.current >= 5) {
        setControlledUrl(null);
        setInputOutage("lost");
        console.log("[cdp-input] Max reconnect attempts reached, giving up");
        if (!gaveUpLoggedRef.current) {
          gaveUpLoggedRef.current = true;
          logging.warn("Stream gave up", {
            stream: "cdp_input",
            browser_session_id: browserSessionId,
            workflow_run_id: workflowRunId,
            reason: "reconnect_exhausted",
            reconnect_attempts: inputReconnectAttemptsRef.current,
          });
        }
        return;
      }
      setInputOutage("reconnecting");
      inputReconnectTimerRef.current = setTimeout(() => {
        inputReconnectAttemptsRef.current += 1;
        console.log(
          `[cdp-input] Reconnecting (attempt ${inputReconnectAttemptsRef.current}/5)`,
        );
        void dialInputWs();
      }, streamReconnectDelayMs(inputReconnectAttemptsRef.current));
    }

    async function dialInputWs() {
      try {
        const protocols = await getWebSocketProtocols(credentialGetter);
        if (stopped) return;
        // A missing token can be temporary. Connecting without it causes a final close.
        if (!hasWebSocketCredential(protocols)) {
          throw new Error("No credential");
        }
        connectInputWs(protocols);
      } catch (e) {
        if (stopped) return;
        console.error("[cdp-input] Failed to connect to input socket", e);
        scheduleReconnect();
      }
    }

    void dialInputWs();

    return () => {
      stopped = true;
      if (inputReconnectTimerRef.current) {
        clearTimeout(inputReconnectTimerRef.current);
        inputReconnectTimerRef.current = null;
      }
      if (inputSocketRef.current) {
        inputSocketRef.current.close();
        inputSocketRef.current = null;
      }
      setInputReady(false);
      setInputOutage(null);
      setConsoleAvailable(false);
      settlePendingEvaluations("The connection to the browser closed.");
      cancelPendingMouseMove();
    };
  }, [interactive, inputWsUrl, credentialGetter, clientId, logging]);

  useEffect(() => {
    return () => {
      cancelPendingMouseMove();
    };
  }, [userIsControlling]);

  useEffect(() => {
    // A stale error from a prior take-control stint should not linger next to a page
    // that has since been ceded, retaken, and possibly navigated by other means.
    setNavigateError(null);
    setPendingNavigations(0);
    setSelectPopupState(null);
    const ws = inputSocketRef.current;
    const kind = userIsControlling ? "take-control" : "cede-control";
    if (!ws || ws.readyState !== WebSocket.OPEN) {
      return;
    }
    console.log(`[cdp-input] Sending ${kind}`);
    ws.send(JSON.stringify({ kind }));
    if (userIsControlling) {
      inputEventCountRef.current = 0;
    }
  }, [userIsControlling]);

  useEffect(() => {
    if (controlTaken) {
      containerRef.current?.focus();
    } else {
      containerRef.current?.blur();
    }
  }, [controlTaken]);

  useEffect(() => {
    // An outage removes the address field at once and the whole picture later, each with its focus.
    // Take the focus back only if nothing else has it, in this page or around an embedded view.
    if (
      userIsControlling &&
      pictureShown &&
      document.hasFocus() &&
      document.activeElement === document.body
    ) {
      containerRef.current?.focus({ preventScroll: true });
    }
  }, [userIsControlling, pictureShown]);

  // Wheel event listener (needs non-passive to preventDefault)
  useEffect(() => {
    if (!interactive || !userIsControlling || !pictureShown) return;
    const el = containerRef.current;
    if (!el) return;

    const flushWheelEvents = () => {
      wheelAnimationFrameRef.current = null;
      const event = wheelAccumulatorRef.current;
      wheelAccumulatorRef.current = null;
      const ws = inputSocketRef.current;
      if (
        event &&
        (event.deltaX !== 0 || event.deltaY !== 0) &&
        ws?.readyState === WebSocket.OPEN
      ) {
        ws.send(
          JSON.stringify({
            type: "wheelEvent",
            x: event.x,
            y: event.y,
            deltaX: Math.round(event.deltaX),
            deltaY: Math.round(event.deltaY),
            modifiers: event.modifiers,
          }),
        );
      }
    };

    const handler = (e: WheelEvent) => {
      if (
        e.target instanceof Element &&
        e.target.closest(`[${STREAM_POPUP_ATTRIBUTE}]`)
      ) {
        return;
      }
      e.preventDefault();
      const ws = inputSocketRef.current;
      if (!ws || ws.readyState !== WebSocket.OPEN) return;

      const img = el.querySelector("img");
      if (!img) return;

      const rect = img.getBoundingClientRect();
      const coords = mapCoordinates(
        e.clientX,
        e.clientY,
        rect,
        viewportWidth,
        viewportHeight,
      );
      if (!coords) return;

      const accumulated = wheelAccumulatorRef.current;
      wheelAccumulatorRef.current = {
        deltaX: (accumulated?.deltaX ?? 0) + e.deltaX,
        deltaY: (accumulated?.deltaY ?? 0) + e.deltaY,
        x: coords.x,
        y: coords.y,
        modifiers: getModifiers(e),
      };
      if (accumulated === null) {
        wheelAnimationFrameRef.current =
          requestAnimationFrame(flushWheelEvents);
      }
    };

    el.addEventListener("wheel", handler, { passive: false });
    return () => {
      el.removeEventListener("wheel", handler);
      if (wheelAnimationFrameRef.current !== null) {
        cancelAnimationFrame(wheelAnimationFrameRef.current);
        wheelAnimationFrameRef.current = null;
      }
      wheelAccumulatorRef.current = null;
    };
  }, [
    interactive,
    userIsControlling,
    pictureShown,
    viewportWidth,
    viewportHeight,
  ]);

  const sendInputEvent = useCallback((payload: Record<string, unknown>) => {
    const ws = inputSocketRef.current;
    if (!ws || ws.readyState !== WebSocket.OPEN) {
      if (inputEventCountRef.current < 3) {
        console.log(
          "[cdp-input] Event dropped (ws not open):",
          payload.type,
          payload.eventType,
        );
        inputEventCountRef.current++;
      }
      return false;
    }
    if (inputEventCountRef.current < 3) {
      console.log("[cdp-input] Sending:", payload.type, payload.eventType);
      inputEventCountRef.current++;
    }
    onInputRef.current?.();
    ws.send(JSON.stringify(payload));
    return true;
  }, []);

  const insertText = useCallback(
    (text: string) =>
      serverClipboardRef.current &&
      sendInputEvent({ type: "insertText", text }),
    [sendInputEvent],
  );
  const copySelection = useCallback(
    () =>
      serverClipboardRef.current && sendInputEvent({ type: "copySelection" }),
    [sendInputEvent],
  );

  const closeSelectPopup = useCallback(
    (payload: Record<string, unknown>) => {
      if (!selectPopupOpenRef.current) return;
      selectPopupOpenRef.current = false;
      setSelectPopupState(null);
      sendInputEvent(payload);
      containerRef.current?.focus();
    },
    [sendInputEvent],
  );
  const chooseSelectOption = useCallback(
    (index: number) => closeSelectPopup({ type: "selectOption", index }),
    [closeSelectPopup],
  );
  const dismissSelectPopup = useCallback(
    () => closeSelectPopup({ type: "selectDismiss" }),
    [closeSelectPopup],
  );

  const flushMouseMove = useCallback(() => {
    mouseMoveAnimationFrameRef.current = null;
    const payload = pendingMouseMoveRef.current;
    pendingMouseMoveRef.current = null;
    if (payload) {
      sendInputEvent(payload);
    }
  }, [sendInputEvent]);

  useEffect(() => {
    if (!interactive || !userIsControlling) return;
    // The frame's own onMouseUp runs first and clears pressRef; this only sees releases elsewhere.
    const releaseElsewhere = (e: MouseEvent) => {
      const press = pressRef.current;
      pressRef.current = null;
      if (!press?.forwarded) return;
      cancelPendingMouseMove();
      sendInputEvent({
        type: "mouseEvent",
        eventType: "mouseReleased",
        x: press.x,
        y: press.y,
        button: press.button,
        buttons: mouseButtons(e),
        clickCount: Math.max(1, Math.min(e.detail || 1, 3)),
        modifiers: getModifiers(e),
      });
    };
    window.addEventListener("mouseup", releaseElsewhere);
    return () => {
      window.removeEventListener("mouseup", releaseElsewhere);
      pressRef.current = null;
    };
  }, [interactive, userIsControlling, sendInputEvent]);

  const handleMouseDown = useCallback(
    (e: React.MouseEvent<HTMLImageElement>) => {
      cancelPendingMouseMove();
      if (!interactive || !userIsControlling) return;
      const button = mouseButtonName(e.button);
      // Like Chrome's own popup, a press outside an open list only closes it.
      if (selectPopupOpenRef.current) {
        pressRef.current = {
          x: 0,
          y: 0,
          button,
          forwarded: false,
          clientX: e.clientX,
          clientY: e.clientY,
          dragging: false,
        };
        dismissSelectPopup();
        return;
      }
      const coords = mapMouseCoordinates(e, viewportWidth, viewportHeight);
      if (!coords) return;
      pressRef.current = {
        ...coords,
        button,
        forwarded: true,
        clientX: e.clientX,
        clientY: e.clientY,
        dragging: false,
      };
      sendInputEvent({
        type: "mouseEvent",
        eventType: "mousePressed",
        x: coords.x,
        y: coords.y,
        button: mouseButtonName(e.button),
        buttons: mouseButtons(e) | mouseButtonBit(e.button),
        clickCount: Math.max(1, Math.min(e.detail || 1, 3)),
        modifiers: getModifiers(e),
      });
    },
    [
      interactive,
      userIsControlling,
      viewportWidth,
      viewportHeight,
      sendInputEvent,
      dismissSelectPopup,
    ],
  );

  const handleMouseUp = useCallback(
    (e: React.MouseEvent<HTMLImageElement>) => {
      cancelPendingMouseMove();
      if (!interactive || !userIsControlling) return;
      const press = pressRef.current;
      pressRef.current = null;
      if (press && !press.forwarded) return;
      const coords =
        mapMouseCoordinates(e, viewportWidth, viewportHeight) ?? press;
      if (!coords) return;
      sendInputEvent({
        type: "mouseEvent",
        eventType: "mouseReleased",
        x: coords.x,
        y: coords.y,
        button: mouseButtonName(e.button),
        buttons: mouseButtons(e),
        clickCount: Math.max(1, Math.min(e.detail || 1, 3)),
        modifiers: getModifiers(e),
      });
    },
    [
      interactive,
      userIsControlling,
      viewportWidth,
      viewportHeight,
      sendInputEvent,
    ],
  );

  const handleMouseMove = useCallback(
    (e: React.MouseEvent<HTMLImageElement>) => {
      if (!interactive || !userIsControlling) return;
      const coords = mapMouseCoordinates(e, viewportWidth, viewportHeight);
      if (!coords) return;
      // A move with a button held is a drag (a scrollbar thumb, a slider, a text selection): Chrome
      // only drags when the move itself carries the held buttons, and a buttonless move ends the drag.
      // The frame is scaled down, so moves are dropped until a press leaves a dead zone.
      const press = pressRef.current;
      if (press?.forwarded && !press.dragging) {
        if (
          Math.hypot(e.clientX - press.clientX, e.clientY - press.clientY) <=
          DRAG_DEAD_ZONE_PX
        ) {
          return;
        }
        press.dragging = true;
      }
      if (press?.dragging) {
        // A drag that ends outside the frame is released where it last was, not back at the press point.
        press.x = coords.x;
        press.y = coords.y;
      }
      const buttons = press?.dragging ? mouseButtons(e) : 0;
      const payload = {
        type: "mouseEvent",
        eventType: "mouseMoved",
        x: coords.x,
        y: coords.y,
        button: heldButtonName(buttons),
        buttons,
        clickCount: 0,
        modifiers: getModifiers(e),
      };
      const ws = inputSocketRef.current;
      if (
        ws?.readyState === WebSocket.OPEN &&
        ws.bufferedAmount > MOUSE_MOVE_BUFFER_THRESHOLD
      ) {
        pendingMouseMoveRef.current = payload;
        if (mouseMoveAnimationFrameRef.current === null) {
          mouseMoveAnimationFrameRef.current =
            requestAnimationFrame(flushMouseMove);
        }
        return;
      }
      cancelPendingMouseMove();
      sendInputEvent(payload);
    },
    [
      interactive,
      userIsControlling,
      viewportWidth,
      viewportHeight,
      flushMouseMove,
      sendInputEvent,
    ],
  );

  // Ctrl/Cmd+V reads the clipboard through the browser's own paste event, which needs no clipboard
  // permission; a denied or unanswered permission prompt otherwise made the paste silently fail.
  const nativePasteTimerRef = useRef<ReturnType<typeof setTimeout> | null>(
    null,
  );
  // On macOS the Edit menu's paste event follows the keydown, so the fallback may win the race. A late
  // event is dropped once the clipboard read has pasted, and used if that read is pending or failed.
  const fallbackPasteRef = useRef<{
    startedAt: number;
    pasted: boolean;
  } | null>(null);
  const cancelNativePasteWait = useCallback(() => {
    if (nativePasteTimerRef.current === null) return false;
    clearTimeout(nativePasteTimerRef.current);
    nativePasteTimerRef.current = null;
    return true;
  }, []);
  useEffect(() => {
    const takeNativePaste = (event: ClipboardEvent) => {
      if (isEditableTarget(event.target)) return;
      if (!cancelNativePasteWait()) {
        const fallback = fallbackPasteRef.current;
        if (fallback === null) return;
        if (Date.now() - fallback.startedAt > LATE_NATIVE_PASTE_WINDOW_MS) {
          // This paste is delivered by the default handler, so a read still waiting on its prompt must not paste again.
          fallbackPasteRef.current = null;
          return;
        }
        fallbackPasteRef.current = null;
        event.preventDefault();
        event.stopPropagation();
        if (fallback.pasted) return;
        onClipboardPasteRef.current?.(
          event.clipboardData?.getData("text/plain") ?? "",
        );
        return;
      }
      fallbackPasteRef.current = null;
      event.preventDefault();
      event.stopPropagation();
      onClipboardPasteRef.current?.(
        event.clipboardData?.getData("text/plain") ?? "",
      );
    };
    document.addEventListener("paste", takeNativePaste, true);
    return () => {
      document.removeEventListener("paste", takeNativePaste, true);
      cancelNativePasteWait();
    };
  }, [cancelNativePasteWait]);
  useEffect(() => {
    if (interactive && userIsControlling) return;
    cancelNativePasteWait();
    fallbackPasteRef.current = null;
  }, [interactive, userIsControlling, cancelNativePasteWait]);

  const handleKeyDown = useCallback(
    (e: React.KeyboardEvent) => {
      if (!interactive || !userIsControlling) return;
      if (isShortcut(e, "v") && !onClipboardPasteRef.current) {
        interceptedKeysRef.current.add(e.code);
        e.stopPropagation();
        return;
      }
      const clipboardModifier = e.metaKey || e.ctrlKey;
      const key = e.key.toLowerCase();
      if (
        clipboardModifier &&
        !e.altKey &&
        key === "v" &&
        onClipboardPasteRef.current
      ) {
        // Left to run its default, so the browser fires the paste event that takeNativePaste reads.
        interceptedKeysRef.current.add(e.code);
        cancelNativePasteWait();
        fallbackPasteRef.current = null;
        nativePasteTimerRef.current = setTimeout(() => {
          nativePasteTimerRef.current = null;
          if (typeof navigator.clipboard?.readText !== "function") {
            pasteClipboard();
            return;
          }
          const fallback = { startedAt: Date.now(), pasted: false };
          fallbackPasteRef.current = fallback;
          navigator.clipboard
            .readText()
            .then((text) => {
              if (fallbackPasteRef.current !== fallback) return;
              fallback.pasted = true;
              onClipboardPasteRef.current?.(text);
            })
            .catch((error) => {
              if (fallbackPasteRef.current !== fallback) return;
              console.error("Failed to read clipboard contents:", error);
              // The late paste event may still deliver the text, so the error waits out that window.
              const remaining =
                LATE_NATIVE_PASTE_WINDOW_MS - (Date.now() - fallback.startedAt);
              setTimeout(
                () => {
                  if (fallbackPasteRef.current !== fallback) return;
                  fallbackPasteRef.current = null;
                  onClipboardPasteErrorRef.current?.();
                },
                Math.max(0, remaining),
              );
            });
        }, NATIVE_PASTE_WAIT_MS);
        return;
      }
      e.preventDefault();
      if (
        e.key === "F12" &&
        !e.altKey &&
        !e.ctrlKey &&
        !e.metaKey &&
        !e.shiftKey &&
        onToggleConsoleRef.current &&
        consoleAvailableRef.current
      ) {
        interceptedKeysRef.current.add(e.code);
        if (!e.repeat) {
          onToggleConsoleRef.current();
        }
        return;
      }
      if (isShortcut(e, "c") && !onClipboardCopyRef.current) {
        interceptedKeysRef.current.add(e.code);
        e.stopPropagation();
        copySelection();
        return;
      }
      if (isShortcut(e, "c") && onClipboardCopyRef.current) {
        onClipboardCopyRef.current();
        if (!forwardCopyShortcutRef.current) {
          interceptedKeysRef.current.add(e.code);
          return;
        }
      }
      interceptedKeysRef.current.delete(e.code);
      const isPrintable =
        e.key.length === 1 && !e.metaKey && (!e.ctrlKey || e.altKey);
      const windowsVirtualKeyCode = virtualKeyCodeFor(e);
      const payload: Record<string, unknown> = {
        type: "keyEvent",
        eventType: isPrintable ? "keyDown" : "rawKeyDown",
        key: e.key,
        code: e.code,
        text: isPrintable ? e.key : "",
        modifiers: getModifiers(e),
      };
      if (windowsVirtualKeyCode !== undefined) {
        payload.windowsVirtualKeyCode = windowsVirtualKeyCode;
      }
      const commands = editingCommandsFor(e);
      if (commands.length) payload.commands = commands;
      sendInputEvent(payload);
    },
    [
      interactive,
      userIsControlling,
      sendInputEvent,
      pasteClipboard,
      copySelection,
      cancelNativePasteWait,
    ],
  );

  // Menu-driven pastes land here. A Cmd/Ctrl+V paste event never does: the document capture listener
  // above takes it first and stops its propagation.
  const handlePaste = useCallback(
    (e: React.ClipboardEvent) => {
      if (!interactive || !userIsControlling) return;
      // The URL bar input lives inside the container; its own paste must stay local.
      if (isEditableTarget(e.target)) return;
      const text = e.clipboardData.getData("text/plain");
      if (!text) return;
      e.preventDefault();
      e.stopPropagation();
      if (onClipboardPasteRef.current) {
        onClipboardPasteRef.current(text);
      } else {
        sendInputEvent({ type: "insertText", text });
      }
    },
    [interactive, userIsControlling, sendInputEvent],
  );

  const handleKeyUp = useCallback(
    (e: React.KeyboardEvent) => {
      if (!interactive || !userIsControlling) return;
      e.preventDefault();
      if (interceptedKeysRef.current.delete(e.code)) {
        return;
      }
      const windowsVirtualKeyCode = virtualKeyCodeFor(e);
      const payload: Record<string, unknown> = {
        type: "keyEvent",
        eventType: "keyUp",
        key: e.key,
        code: e.code,
        modifiers: getModifiers(e),
      };
      if (windowsVirtualKeyCode !== undefined) {
        payload.windowsVirtualKeyCode = windowsVirtualKeyCode;
      }
      sendInputEvent(payload);
    },
    [interactive, userIsControlling, sendInputEvent],
  );

  useEffect(() => {
    if (pendingNavigations === 0) {
      return;
    }
    const timeout = setTimeout(
      () => setPendingNavigations(0),
      NAVIGATION_SIGN_LIMIT_MS,
    );
    return () => clearTimeout(timeout);
  }, [pendingNavigations]);

  const sendNavigation = useCallback(
    (payload: Record<string, unknown>) => {
      setNavigateError(null);
      // A server that predates navigate-done would leave the sign up for the whole limit.
      if (sendInputEvent(payload) && serverNavigateDoneRef.current) {
        setPendingNavigations((count) => count + 1);
      }
    },
    [sendInputEvent],
  );

  const navigate = useCallback(
    (url: string) => {
      if (!interactive || !userIsControlling) return;
      sendNavigation({ type: "navigateEvent", url });
    },
    [interactive, userIsControlling, sendNavigation],
  );

  const historyNavigate = useCallback(
    (action: HistoryAction) => {
      if (!interactive || !userIsControlling) return;
      sendNavigation({ type: HISTORY_EVENT_TYPES[action] });
    },
    [interactive, userIsControlling, sendNavigation],
  );

  const evaluateExpression = useCallback(
    (expression: string): Promise<ConsoleResult> => {
      const ws = inputSocketRef.current;
      if (!ws || ws.readyState !== WebSocket.OPEN) {
        return Promise.resolve({
          status: "error",
          text: "Not connected to the browser.",
        });
      }
      consoleRequestCounterRef.current += 1;
      const id = `console-${consoleRequestCounterRef.current}`;
      return new Promise((resolve) => {
        const timer = setTimeout(() => {
          if (pendingEvaluationsRef.current.delete(id)) {
            resolve({ status: "timeout", text: "No reply from the browser." });
          }
        }, CONSOLE_CLIENT_TIMEOUT_MS);
        pendingEvaluationsRef.current.set(id, (result) => {
          clearTimeout(timer);
          resolve(result);
        });
        ws.send(JSON.stringify({ kind: "evaluate", id, expression }));
      });
    },
    [],
  );

  return {
    userIsControlling,
    setUserIsControlling,
    inputReady,
    inputOutage,
    containerRef,
    handlers: {
      handleMouseDown,
      handleMouseUp,
      handleMouseMove,
      handleKeyDown,
      handleKeyUp,
      handlePaste,
    },
    navigate,
    historyNavigate,
    navigateError,
    isNavigating: pendingNavigations > 0,
    pasteClipboard,
    insertText,
    copySelection,
    consoleAvailable,
    evaluateExpression,
    selectPopup: selectPopupState && {
      ...selectPopupState,
      choose: chooseSelectOption,
      dismiss: dismissSelectPopup,
    },
  };
}
