import { useCallback, useEffect, useRef, useState } from "react";
import { useParams } from "react-router-dom";

import { BrowserSessionStream } from "@/routes/browserSessions/BrowserSessionStream";
import type { StreamState } from "@/routes/streaming/streamState";
import {
  readEmbedTokenClaims,
  setEmbedStreamToken,
  type EmbedTokenClaims,
} from "@/util/embedStreamToken";

const READY_MESSAGE = "skyvern:embed:ready";
const TOKEN_MESSAGE = "skyvern:embed:token";
const TOKEN_EXPIRING_MESSAGE = "skyvern:embed:token-expiring";
const STATE_MESSAGE = "skyvern:embed:state";
const READY_RETRY_MS = 1000;
const READY_MAX_ATTEMPTS = 30;
const TOKEN_REFRESH_LEAD_MS = 60_000;

type Status = "not-framed" | "waiting" | "invalid-token" | "ready";

function BrowserSessionEmbed() {
  const { browserSessionId } = useParams<{ browserSessionId: string }>();
  const isFramed = window.parent !== window;
  const [status, setStatus] = useState<Status>(
    isFramed ? "waiting" : "not-framed",
  );
  const [claims, setClaims] = useState<EmbedTokenClaims | null>(null);
  const claimsRef = useRef<EmbedTokenClaims | null>(null);

  useEffect(() => {
    return () => setEmbedStreamToken(null);
  }, []);

  useEffect(() => {
    if (!isFramed || !browserSessionId) {
      return;
    }

    const handleMessage = (event: MessageEvent) => {
      if (event.source !== window.parent) {
        return;
      }
      const data: unknown = event.data;
      if (
        typeof data !== "object" ||
        data === null ||
        (data as { type?: unknown }).type !== TOKEN_MESSAGE
      ) {
        return;
      }
      const token = (data as { token?: unknown }).token;
      const tokenClaims =
        typeof token === "string" ? readEmbedTokenClaims(token) : null;
      // The parent's origin must be the one the integrating backend minted the token for.
      if (
        typeof token !== "string" ||
        !tokenClaims ||
        tokenClaims.browserSessionId !== browserSessionId ||
        tokenClaims.parentOrigin !== event.origin ||
        tokenClaims.expiresAtMs <= Date.now()
      ) {
        if (!claimsRef.current) {
          setStatus("invalid-token");
        }
        return;
      }
      setEmbedStreamToken(token);
      claimsRef.current = tokenClaims;
      setClaims(tokenClaims);
      setStatus("ready");
    };

    window.addEventListener("message", handleMessage);

    // Announcing readiness carries no secret, so any origin may hear it.
    let attempts = 0;
    const announce = () => {
      if (claimsRef.current || attempts >= READY_MAX_ATTEMPTS) {
        clearInterval(timer);
        return;
      }
      attempts += 1;
      window.parent.postMessage({ type: READY_MESSAGE, browserSessionId }, "*");
    };
    const timer = setInterval(announce, READY_RETRY_MS);
    announce();

    return () => {
      window.removeEventListener("message", handleMessage);
      clearInterval(timer);
    };
  }, [browserSessionId, isFramed]);

  useEffect(() => {
    if (!claims) {
      return;
    }
    const remainingMs = claims.expiresAtMs - Date.now();
    // Short-lived tokens would otherwise ask for a new token as soon as they arrive.
    const delay = Math.max(
      0,
      remainingMs - Math.min(TOKEN_REFRESH_LEAD_MS, remainingMs / 2),
    );
    const timer = setTimeout(() => {
      window.parent.postMessage(
        {
          type: TOKEN_EXPIRING_MESSAGE,
          browserSessionId: claims.browserSessionId,
          expiresAt: new Date(claims.expiresAtMs).toISOString(),
        },
        claims.parentOrigin,
      );
    }, delay);
    return () => clearTimeout(timer);
  }, [claims]);

  const handleStreamStateChange = useCallback((state: StreamState) => {
    const current = claimsRef.current;
    if (!current) {
      return;
    }
    window.parent.postMessage(
      {
        type: STATE_MESSAGE,
        browserSessionId: current.browserSessionId,
        state,
      },
      current.parentOrigin,
    );
  }, []);

  if (status === "ready" && claims && browserSessionId) {
    const canControl = claims.permission === "control";
    return (
      <div className="h-screen w-screen overflow-hidden bg-slate-elevation1">
        {/* The embed token only authorizes the CDP screencast and CDP input, so VNC sessions use the same CDP fallback as the session page. */}
        <BrowserSessionStream
          browserSessionId={browserSessionId}
          interactive={canControl}
          showControlButtons={canControl}
          enableUrlInput={canControl}
          forceCdp
          disableMessageChannel
          centered
          onStreamStateChange={handleStreamStateChange}
        />
      </div>
    );
  }

  const message =
    status === "not-framed"
      ? "This page only works inside an approved embedding site."
      : status === "invalid-token"
        ? "This embed link is not valid for this page. Ask the embedding site to reload it."
        : "Connecting to the browser session...";

  return (
    <div className="flex h-screen w-screen items-center justify-center bg-slate-elevation1 p-6 text-center text-sm text-slate-400">
      {message}
    </div>
  );
}

export { BrowserSessionEmbed };
