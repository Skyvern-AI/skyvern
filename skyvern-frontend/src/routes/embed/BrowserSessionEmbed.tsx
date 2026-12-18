import { useCallback, useEffect, useRef, useState } from "react";
import { useParams } from "react-router-dom";

import { BrowserSessionStream } from "@/routes/browserSessions/BrowserSessionStream";
import type { StreamState } from "@/routes/streaming/streamState";
import {
  readEmbedTokenClaims,
  setEmbedStreamToken,
  type EmbedTokenClaims,
} from "@/util/embedStreamToken";
import { runsApiBaseUrl } from "@/util/env";

const READY_MESSAGE = "skyvern:embed:ready";
const TOKEN_MESSAGE = "skyvern:embed:token";
const TOKEN_EXPIRING_MESSAGE = "skyvern:embed:token-expiring";
const TOKEN_REFRESH_FAILED_MESSAGE = "skyvern:embed:token-refresh-failed";
const STATE_MESSAGE = "skyvern:embed:state";
const READY_RETRY_MS = 1000;
const READY_MAX_ATTEMPTS = 30;
const TOKEN_REFRESH_LEAD_MS = 60_000;
const REFRESH_RETRY_BASE_MS = 1000;
const REFRESH_MAX_RETRIES = 5;

type Status = "not-framed" | "waiting" | "invalid-token" | "ready";

const EXCHANGE_ATTEMPTS = 3;
const EXCHANGE_RETRY_BASE_MS = 500;

// The parent posts a single-use token; trading it here means a leaked or logged copy is worthless once used.
async function exchangeEmbedToken(
  browserSessionId: string,
  token: string,
): Promise<string | null> {
  for (let attempt = 0; attempt < EXCHANGE_ATTEMPTS; attempt++) {
    if (attempt > 0) {
      await new Promise((resolve) =>
        setTimeout(resolve, EXCHANGE_RETRY_BASE_MS * 2 ** (attempt - 1)),
      );
    }
    let response: Response;
    try {
      response = await fetch(
        `${runsApiBaseUrl.replace(/\/$/, "")}/browser_sessions/${encodeURIComponent(browserSessionId)}/embed_tokens/exchange`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ token }),
          credentials: "omit",
          cache: "no-store",
        },
      );
    } catch {
      continue;
    }
    // The server spends the token only after every check passes, so a server error leaves it worth retrying.
    if (response.status >= 500) {
      continue;
    }
    if (!response.ok) {
      return null;
    }
    try {
      const body: unknown = await response.json();
      const viewerToken = (body as { token?: unknown } | null)?.token;
      return typeof viewerToken === "string" ? viewerToken : null;
    } catch {
      return null;
    }
  }
  return null;
}

function requestNewToken(claims: EmbedTokenClaims) {
  window.parent.postMessage(
    {
      type: TOKEN_EXPIRING_MESSAGE,
      browserSessionId: claims.browserSessionId,
      expiresAt: new Date(claims.expiresAtMs).toISOString(),
    },
    claims.parentOrigin,
  );
}

function BrowserSessionEmbed() {
  const { browserSessionId } = useParams<{ browserSessionId: string }>();
  const isFramed = window.parent !== window;
  const [status, setStatus] = useState<Status>(
    isFramed ? "waiting" : "not-framed",
  );
  const [claims, setClaims] = useState<EmbedTokenClaims | null>(null);
  const claimsRef = useRef<EmbedTokenClaims | null>(null);
  const seenTokensRef = useRef<Set<string>>(new Set());
  const latestExchangeRef = useRef(0);
  const failedRefreshesRef = useRef(0);

  useEffect(() => {
    return () => setEmbedStreamToken(null);
  }, []);

  useEffect(() => {
    if (!isFramed || !browserSessionId) {
      return;
    }

    let active = true;
    let retryTimer: ReturnType<typeof setTimeout> | undefined;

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
        tokenClaims.parentOrigin !== event.origin
      ) {
        if (!claimsRef.current) {
          setStatus("invalid-token");
        }
        return;
      }
      if (seenTokensRef.current.has(token)) {
        return;
      }
      seenTokensRef.current.add(token);
      const exchange = ++latestExchangeRef.current;
      void exchangeEmbedToken(browserSessionId, token).then((viewerToken) => {
        // A late answer for an older token must not replace a newer one, or revive a token after unmount.
        if (!active || exchange !== latestExchangeRef.current) {
          return;
        }
        const viewerClaims = viewerToken
          ? readEmbedTokenClaims(viewerToken)
          : null;
        if (
          !viewerToken ||
          !viewerClaims ||
          viewerClaims.browserSessionId !== browserSessionId ||
          viewerClaims.parentOrigin !== tokenClaims.parentOrigin
        ) {
          const current = claimsRef.current;
          if (current) {
            // Back off so a parent that can mint but never gets a usable token does not loop.
            const attempt = failedRefreshesRef.current++;
            if (attempt < REFRESH_MAX_RETRIES) {
              clearTimeout(retryTimer);
              retryTimer = setTimeout(
                () => requestNewToken(current),
                REFRESH_RETRY_BASE_MS * 2 ** attempt,
              );
            } else if (attempt === REFRESH_MAX_RETRIES) {
              window.parent.postMessage(
                {
                  type: TOKEN_REFRESH_FAILED_MESSAGE,
                  browserSessionId: current.browserSessionId,
                },
                current.parentOrigin,
              );
              clearTimeout(retryTimer);
              retryTimer = setTimeout(
                () => {
                  setEmbedStreamToken(null);
                  setStatus("invalid-token");
                },
                Math.max(0, current.expiresAtMs - Date.now()),
              );
            }
          } else {
            setStatus("invalid-token");
          }
          return;
        }
        clearTimeout(retryTimer);
        failedRefreshesRef.current = 0;
        setEmbedStreamToken(viewerToken);
        claimsRef.current = viewerClaims;
        setClaims(viewerClaims);
        setStatus("ready");
      });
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
      active = false;
      clearTimeout(retryTimer);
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
    const timer = setTimeout(() => requestNewToken(claims), delay);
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
        <BrowserSessionStream
          browserSessionId={browserSessionId}
          interactive={canControl}
          showControlButtons={canControl}
          enableUrlInput={canControl}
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
