import { useCallback, useEffect, useRef, useState } from "react";

import { toast } from "@/components/ui/use-toast";
import { copyText } from "@/util/copyText";
import { newWssBaseUrl } from "@/util/env";

import { useWebSocketParams } from "./webSocketParams";

function toastCopyFailed() {
  toast({
    variant: "destructive",
    title: "Failed to write to Clipboard",
    description: "The text could not be copied to your clipboard.",
  });
}

// Copying with nothing selected leaves the local clipboard alone, as a native Cmd/Ctrl+C does.
export function writeCopiedText(text: string) {
  if (!text) {
    return;
  }
  copyText(text)
    .then((success) => {
      if (success) {
        toast({
          title: "Copied to Clipboard",
          description: "The text has been copied to your clipboard.",
        });
      } else {
        toastCopyFailed();
      }
    })
    .catch((err) => {
      console.error("Failed to write to clipboard:", err);
      toastCopyFailed();
    });
}

export interface UseRecordingMessageChannelOptions {
  clientId: string;
  browserSessionId: string | null;
  /** socket lifecycle gate: open the message WS while true */
  enabled: boolean;
  reconnectTrigger?: number;
  onConnectionChange?: (connected: boolean, event?: CloseEvent) => void;
}

interface CommandClipboardCopy {
  kind: "clipboard-copy";
}

interface CommandClipboardPaste {
  kind: "clipboard-paste";
  text: string;
}

// a "Command" is a fire-n-forget out-message - it does not require a response
export type Command = CommandClipboardCopy | CommandClipboardPaste;

export interface UseRecordingMessageChannelResult {
  messageSocket: WebSocket | null;
  isMessageConnected: boolean;
  /** send a command over the message socket if open; false when it was not sent */
  sendCommand: (command: Command) => boolean;
}

const messageInKinds = ["copied-text", "error"] as const;

type MessageInKind = (typeof messageInKinds)[number];

interface MessageInCopiedText {
  kind: "copied-text";
  text: string;
}

interface MessageInError {
  kind: "error";
  failed_kind: string;
  message: string;
}

type MessageIn = MessageInCopiedText | MessageInError;

function getMessage(data: unknown): MessageIn | undefined {
  if (!data) {
    return;
  }

  if (typeof data !== "object") {
    return;
  }

  if (!("kind" in data)) {
    return;
  }

  const k = data.kind;

  if (typeof k !== "string") {
    return;
  }

  if (!messageInKinds.includes(k as MessageInKind)) {
    return;
  }

  const kind = k as MessageInKind;

  switch (kind) {
    case "copied-text": {
      if ("text" in data && typeof data.text === "string") {
        return {
          kind: "copied-text",
          text: data.text,
        };
      }
      break;
    }
    case "error": {
      if (
        "failed_kind" in data &&
        typeof data.failed_kind === "string" &&
        "message" in data &&
        typeof data.message === "string"
      ) {
        return {
          kind: "error",
          failed_kind: data.failed_kind,
          message: data.message,
        };
      }
      break;
    }
    default: {
      const _exhaustive: never = kind;
      return _exhaustive;
    }
  }
}

const CLIPBOARD_FAILURE_TITLES: Record<string, string> = {
  "clipboard-paste": "Paste failed",
  "clipboard-copy": "Copy failed",
};

function handleMessage(data: unknown) {
  const message = getMessage(data);

  if (!message) {
    console.warn("Unknown message received on message channel:", data);
    return;
  }

  const kind = message.kind;

  switch (kind) {
    case "copied-text": {
      writeCopiedText(message.text);
      break;
    }
    case "error": {
      if (CLIPBOARD_FAILURE_TITLES[message.failed_kind]) {
        toast({
          variant: "destructive",
          title: CLIPBOARD_FAILURE_TITLES[message.failed_kind],
          description: message.message,
        });
      } else {
        console.warn("Message channel command failed:", message);
      }
      break;
    }
    default: {
      const _exhaustive: never = kind;
      return _exhaustive;
    }
  }
}

export function useRecordingMessageChannel(
  options: UseRecordingMessageChannelOptions,
): UseRecordingMessageChannelResult {
  const { browserSessionId, enabled, reconnectTrigger } = options;
  const [messageSocket, setMessageSocket] = useState<WebSocket | null>(null);
  const [isMessageConnected, setIsMessageConnected] = useState(false);
  const messageSocketRef = useRef<WebSocket | null>(null);
  const getWebSocketParams = useWebSocketParams(options.clientId);
  const optionsRef = useRef(options);
  optionsRef.current = options;

  useEffect(() => {
    setIsMessageConnected(false);
    setMessageSocket(null);
  }, [browserSessionId]);

  useEffect(() => {
    if (!enabled || !browserSessionId) {
      return;
    }

    let ws: WebSocket | null = null;
    let cancelled = false;

    const handleDisconnected = (
      event: CloseEvent,
      disconnectedSocket: WebSocket | null,
    ) => {
      if (
        disconnectedSocket === null ||
        messageSocketRef.current === disconnectedSocket
      ) {
        messageSocketRef.current = null;
        setIsMessageConnected(false);
        setMessageSocket(null);
      }
      if (cancelled) return;
      optionsRef.current.onConnectionChange?.(false, event);
    };

    const connect = async () => {
      const { params, protocols } = await getWebSocketParams();
      if (cancelled) return;
      const messageUrl = `${newWssBaseUrl}/stream/messages/browser_session/${browserSessionId}?${params}`;

      ws = new WebSocket(messageUrl, protocols);

      ws.onopen = () => {
        if (cancelled) return;
        messageSocketRef.current = ws;
        setIsMessageConnected(true);
        setMessageSocket(ws);
        optionsRef.current.onConnectionChange?.(true);
      };

      ws.onmessage = (event) => {
        const data = event.data;

        try {
          handleMessage(JSON.parse(data));
        } catch (e) {
          console.error(
            "Error parsing message from message channel:",
            e,
            event,
          );
        }
      };

      ws.onclose = (event) => {
        handleDisconnected(event, ws);
      };
    };

    void connect().catch((error) => {
      if (cancelled) return;
      console.error("Failed to set up recording message channel:", error);
      handleDisconnected(
        new CloseEvent("close", { code: 1011, reason: "setup_failed" }),
        null,
      );
    });

    return () => {
      cancelled = true;
      messageSocketRef.current = null;
      try {
        ws && ws.close();
      } catch (e) {
        // pass
      }
    };
    // getWebSocketParams changes identity across renders; depending on it reconnects the channel.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [browserSessionId, enabled, reconnectTrigger, options.clientId]);

  const sendCommand = useCallback((command: Command) => {
    const socket = messageSocketRef.current;
    if (!socket || socket.readyState !== WebSocket.OPEN) {
      return false;
    }

    socket.send(JSON.stringify(command));
    return true;
  }, []);

  return { messageSocket, isMessageConnected, sendCommand };
}
