import { nanoid } from "nanoid";
import { flushSync } from "react-dom";

import { browserEmbedsBaseUrl } from "@/routes/browserSessions/browserEmbeds";
import type { StreamState } from "@/routes/streaming/streamState";
import { setEmbedStreamToken } from "@/util/embedStreamToken";
import { safeHttpUrl } from "@/util/httpUrl";
import { readStorage } from "@/util/readStorage";

const origin = new URL(browserEmbedsBaseUrl, window.location.href).origin;
const minute = 60_000;
const passLifetime = 5 * minute;
const day = 24 * 60 * minute;

export type VisitorState =
  | "waiting"
  | "unavailable"
  | "full"
  | "closed"
  | "off"
  | {
      sessionId: string;
      initialUrl?: string;
      visited: boolean;
      minutes: number;
    };

type Pass = {
  browser_session_id: string;
  token: string;
  resume_token: string;
  expires_at: string;
  browser_ends_at: string;
  resumed: boolean;
};

// Safari loses what a page writes to sessionStorage on its way out, and Firefox can show the next page an old copy.
// So only the name of the tab stands there, and localStorage holds what the tab left.
const leftKey = "skyvern.browserEmbed.left.";

async function takeLeft(key: string, signal: AbortSignal) {
  const tab = readStorage(() => sessionStorage.getItem(key));
  if (!tab) return null;
  const find = () => readStorage(() => localStorage.getItem(leftKey + tab));
  let left = find();
  // Firefox can store what a page left more than a second after the next page has started.
  const giveUpAt = Date.now() + 3000;
  while (!left && Date.now() < giveUpAt) {
    await new Promise((resolve) => setTimeout(resolve, 100));
    if (signal.aborted) return null;
    left = find();
  }
  // A copied tab has the name of a tab that is still open. That browser is not its own.
  if (!left) return null;
  readStorage(() => localStorage.removeItem(leftKey + tab));
  const [leftAt, resumeToken = "", visited, restart, url = ""] =
    left.split(" ");
  // No resume token outlives a pass. The name of the tab does: an old copy can show up hours later.
  if (Math.abs(Date.now() - Number(leftAt)) > passLifetime)
    return { tab, resumeToken: "", visited: false, restart: false, url: "" };
  return {
    tab,
    resumeToken,
    visited: visited === "true",
    restart: restart === "true",
    url,
  };
}

// A tab that never comes back leaves its entry behind.
function forgetOldTabs() {
  readStorage(() => {
    for (const [name, value] of Object.entries(localStorage)) {
      if (name.startsWith(leftKey) && Date.now() - parseInt(value) > day)
        localStorage.removeItem(name);
    }
  });
}

type Result = Pass | "full" | "off" | "closed" | "unavailable";

async function send(
  action: "start" | "renew",
  body: object,
  signal: AbortSignal,
): Promise<Result> {
  for (let attempt = 1; !signal.aborted; attempt++) {
    let response: Response;
    try {
      response = await fetch(`${browserEmbedsBaseUrl}/${action}`, {
        method: "POST",
        credentials: "omit",
        cache: "no-store",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
        signal,
      });
    } catch {
      if (signal.aborted || action === "renew" || attempt >= 3) break;
      await new Promise((resolve) => setTimeout(resolve, attempt * 500));
      continue;
    }
    const data = await response.json().catch(() => null);
    const code = data?.detail?.code;
    if (response.status === 410 && code === "turned_off") return "off";
    if (
      action === "renew" &&
      (response.status === 401 ||
        (response.status === 410 && code === "browser_ended"))
    )
      return "closed";
    if (
      action === "start" &&
      response.status === 409 &&
      code === "too_many_browsers"
    )
      return "full";
    if (
      response.status === 200 &&
      typeof data?.token === "string" &&
      data.token &&
      typeof data.resume_token === "string" &&
      data.resume_token &&
      typeof data.browser_session_id === "string" &&
      data.browser_session_id &&
      typeof data.resumed === "boolean" &&
      typeof data.expires_at === "string" &&
      Number.isFinite(Date.parse(data.expires_at)) &&
      typeof data.browser_ends_at === "string" &&
      Number.isFinite(Date.parse(data.browser_ends_at))
    )
      return data;
    break;
  }
  return "unavailable";
}

async function request(
  action: "start" | "renew",
  body: object,
  parent: AbortSignal,
): Promise<Result> {
  if (parent.aborted) return "unavailable";
  const controller = new AbortController();
  const abort = () => controller.abort();
  parent.addEventListener("abort", abort);
  const timer = window.setTimeout(abort, action === "start" ? 90_000 : 15_000);
  try {
    return await send(action, body, controller.signal);
  } finally {
    window.clearTimeout(timer);
    parent.removeEventListener("abort", abort);
  }
}

export function connectBrowserEmbed(display: (state: VisitorState) => void) {
  const controller = new AbortController();
  const { signal } = controller;
  let readyTimer: number;
  let clockTimer: number;
  let renewTimer: number;
  let retryTimer: number;
  let tab = nanoid();
  let key = "";
  let resumeToken = "";
  let url = "";
  let newBrowserUrl = "";
  let visited = false;
  let initialUrl: string | undefined;
  let restarting = false;
  let pass: Pass | null = null;
  let endsAt = 0;
  let renewing = false;
  let failedAt = 0;
  let failingSince = 0;
  let queued = false;
  let stopped = false;
  let gaveUp = false;
  // "Try again" stands in place of a picture whose browser still runs.
  let asking = false;

  function stop() {
    controller.abort();
    window.clearInterval(readyTimer);
    window.clearInterval(renewTimer);
    window.clearTimeout(clockTimer);
    window.clearTimeout(retryTimer);
    window.removeEventListener("message", receive);
    pass = null;
    setEmbedStreamToken(null);
  }

  function finish(state: "closed" | "off") {
    stop();
    if (state === "off") key = "";
    display(state);
  }

  function tick() {
    window.clearTimeout(clockTimer);
    if (!pass) return;
    const now = Date.now();
    if (now >= endsAt) return finish("closed");
    const minutes = Math.ceil((endsAt - now) / minute);
    display(
      asking
        ? "unavailable"
        : {
            sessionId: pass.browser_session_id,
            initialUrl,
            visited,
            minutes,
          },
    );
    const next = endsAt - Math.min(5, minutes - 1) * minute;
    clockTimer = window.setTimeout(tick, next - now);
  }

  function accept(next: Pass) {
    pass = next;
    failedAt = 0;
    resumeToken = next.resume_token;
    setEmbedStreamToken(next.token);
    // Both timestamps use the server clock. Only the interval transfers to the visitor's clock.
    endsAt =
      Date.now() +
      passLifetime +
      (Date.parse(next.browser_ends_at) - Date.parse(next.expires_at));
    tick();
  }

  async function renew() {
    if (!pass) return;
    if (renewing) {
      queued = true;
      return;
    }
    if (Date.now() >= endsAt) return finish("closed");
    window.clearTimeout(retryTimer);
    renewing = true;
    const wasStopped = stopped;
    const result = await request("renew", { token: pass.token }, signal);
    renewing = false;
    if (signal.aborted) return;
    if (result === "off" || result === "closed") return finish(result);
    if (typeof result === "string") {
      const now = Date.now();
      // An awake page asks again within seconds. After a longer gap it has slept, and its time starts again.
      if (now - failedAt > minute) failingSince = now;
      failedAt = now;
      // The server closes a browser that it has not seen for five minutes.
      if (now - failingSince >= passLifetime) return finish("closed");
      retryTimer = window.setTimeout(renew, 5000);
    } else if (wasStopped && gaveUp) {
      // The same browser had one more try. Now only a new one can help.
      resumeToken = result.resume_token;
      return finish("closed");
    } else {
      if (wasStopped) {
        stopped = false;
        gaveUp = asking = true;
      }
      accept(result);
    }
    if (queued) {
      queued = false;
      void renew();
    }
  }

  function restart(replace: boolean) {
    if (asking && !replace) {
      // Only the picture starts again. The browser stays at the page where the person is.
      asking = false;
      initialUrl = undefined;
      return tick();
    }
    if (replace) {
      restarting = true;
      newBrowserUrl = url;
    }
    window.parent.postMessage({ type: "skyvern:embed:restart" }, origin);
    if (!key) announce();
  }

  async function receive(event: MessageEvent) {
    if (key || event.source !== window.parent || event.origin !== origin)
      return;
    const data = event.data;
    if (
      data?.type !== "skyvern:embed:ticket" ||
      typeof data.ticket !== "string" ||
      !data.ticket ||
      typeof data.browserEmbedId !== "string" ||
      !data.browserEmbedId
    )
      return;
    key = "skyvern.browserEmbed." + data.browserEmbedId;
    window.clearInterval(readyTimer);
    window.removeEventListener("message", receive);
    const left = await takeLeft(key, signal);
    if (signal.aborted) return;
    if (left) {
      ({ tab, resumeToken, visited, restart: restarting, url } = left);
      newBrowserUrl = url;
    }
    readStorage(() => sessionStorage.setItem(key, tab));
    forgetOldTabs();
    const result = await request(
      "start",
      {
        ticket: data.ticket,
        resume_token: resumeToken || null,
        restart: restarting,
      },
      signal,
    );
    if (signal.aborted) return;
    if (result === "off") return finish(result);
    // The browser from before can still run, and "Try again" must bring it back.
    if (result === "full") restarting = false;
    if (typeof result === "string") return display(result);
    if (!result.resumed) {
      initialUrl = newBrowserUrl || undefined;
      visited = initialUrl !== undefined;
    }
    restarting = false;
    newBrowserUrl = "";
    renewTimer = window.setInterval(renew, 2 * minute);
    accept(result);
  }

  function announce() {
    if (signal.aborted || key) return;
    display("waiting");
    window.addEventListener("message", receive);
    let attempts = 0;
    function send() {
      if (attempts === 30) {
        window.clearInterval(readyTimer);
        window.removeEventListener("message", receive);
        display("unavailable");
        return;
      }
      attempts++;
      window.parent.postMessage({ type: "skyvern:embed:ready" }, origin);
    }
    readyTimer = window.setInterval(send, 1000);
    send();
  }

  function leave() {
    if (key) {
      try {
        // Firefox stops this code at its first function call or loop when the page's process ends (bug 2108655).
        // Only a new browser needs the address, and localStorage outlives the tab.
        localStorage.setItem(
          leftKey + tab,
          `${Date.now()} ${resumeToken} ${visited} ${restarting} ${newBrowserUrl}`,
        );
      } catch {
        // Without the storage, the next page gets a new browser.
      }
    }
    // From here on, only what is stored decides which browser comes back.
    key = "";
    stop();
    // The browser can keep this page for "Back": the next person must not see the last picture.
    flushSync(() => display("waiting"));
  }

  function comeBack(event: PageTransitionEvent) {
    if (event.persisted)
      window.parent.postMessage({ type: "skyvern:embed:restart" }, origin);
  }

  window.addEventListener("pagehide", leave);
  window.addEventListener("pageshow", comeBack);
  document.addEventListener(
    "visibilitychange",
    () => {
      if (document.visibilityState === "visible") void renew();
    },
    { signal },
  );
  // StrictMode tears down the first effect before the first announcement.
  queueMicrotask(announce);

  return {
    restart,
    renew,
    streamChanged(state: StreamState) {
      stopped = state === "stopped";
      if (state === "live") gaveUp = false;
      if (stopped) void renew();
    },
    remember(address: string) {
      if (!safeHttpUrl(address)) return;
      url = address;
      visited = true;
    },
    dispose() {
      window.removeEventListener("pagehide", leave);
      window.removeEventListener("pageshow", comeBack);
      stop();
    },
  };
}
