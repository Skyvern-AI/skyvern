import { useEffect, useRef, useState, type ReactNode } from "react";
import { Button } from "@/components/ui/button";
import { BrowserSessionStream } from "@/routes/browserSessions/BrowserSessionStream";
import { connectBrowserEmbed, type VisitorState } from "./browserEmbedSession";

const messages = {
  waiting: "Starting your browser...",
  unavailable: "This browser can't start right now.",
  full: "All browsers for this page are in use. Try again in a few minutes.",
  closed:
    "This browser has closed. In a new one, you'll need to sign in again.",
  off: "This browser was turned off.",
};

function VisitorMessage({
  message,
  children,
}: {
  message: string;
  children?: ReactNode;
}) {
  return (
    <div className="flex h-full flex-col items-center justify-center gap-3 bg-slate-elevation1 p-6 text-center text-sm text-muted-foreground">
      <p role="status">{message}</p>
      {children}
    </div>
  );
}

export function BrowserEmbed() {
  const framed = window.parent !== window;
  const session = useRef<ReturnType<typeof connectBrowserEmbed> | null>(null);
  const [state, setState] = useState<VisitorState>("waiting");

  useEffect(() => {
    if (!framed) return;
    const connection = connectBrowserEmbed(setState);
    session.current = connection;
    return connection.dispose;
  }, [framed]);

  const restart = (replace: boolean) => session.current?.restart(replace);
  if (typeof state === "object") {
    const { minutes } = state;
    return (
      <div className="flex h-dvh w-full flex-col overflow-hidden bg-slate-elevation1">
        {minutes <= 5 && (
          <div className="flex shrink-0 items-center justify-center gap-3 px-2 py-1 text-sm tabular-nums max-md:gap-1 max-md:text-[13px]">
            <span role="status">
              This browser closes in {minutes}{" "}
              {minutes === 1 ? "minute" : "minutes"}.
            </span>
            <Button
              size="sm"
              variant="secondary"
              className="shrink-0 max-md:h-11 max-md:px-2 max-md:text-[13px]"
              onClick={() => restart(true)}
            >
              Start a new browser
            </Button>
          </div>
        )}
        <div className="min-h-0 flex-1">
          <BrowserSessionStream
            browserSessionId={state.sessionId}
            placeholder={<VisitorMessage message={messages.waiting} />}
            autoControl
            enableUrlInput
            disableMessageChannel
            centered
            initialUrl={state.initialUrl}
            visited={state.visited}
            onUrlChange={session.current?.remember}
            onSocketClose={session.current?.renew}
            onStreamStateChange={session.current?.streamChanged}
          />
        </div>
      </div>
    );
  }
  return (
    <div className="h-dvh">
      <VisitorMessage
        message={
          framed
            ? messages[state]
            : "This page only works inside an approved embedding site."
        }
      >
        {framed && state !== "waiting" && state !== "off" && (
          <Button
            variant="secondary"
            className="max-md:h-11"
            onClick={() => restart(state === "closed")}
          >
            {state === "closed" ? "Start a new browser" : "Try again"}
          </Button>
        )}
      </VisitorMessage>
    </div>
  );
}
