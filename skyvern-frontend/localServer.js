import { createHmac, randomBytes, timingSafeEqual } from "node:crypto";
import { existsSync, readFileSync } from "node:fs";
import { createServer } from "http";
import { isIP } from "node:net";
import { fileURLToPath, pathToFileURL } from "node:url";
import { parseEnv } from "node:util";
import handler from "serve-handler";
import open from "open";

const DEFAULT_API_BASE_URL = "http://localhost:8000/api/v1";
const COMPOSE_API_BASE_URL = "http://skyvern:8000/api/v1";
const UI_SESSION_REQUEST_TIMEOUT_MS = 10_000;
const UI_SESSION_CACHE_EXPIRY_BUFFER_MS = 30_000;
const UI_SESSION_NONCE_COOKIE = "skyvern_ui_session_nonce";
const LOOPBACK_HOSTNAMES = new Set(["localhost", "127.0.0.1", "[::1]"]);

const UI_SESSION_NOT_CONFIGURED = "not_configured";
const UI_SESSION_UPSTREAM_UNREACHABLE = "upstream_unreachable";
const UI_SESSION_UPSTREAM_REJECTED = "upstream_rejected";
const UI_SESSION_UPSTREAM_INVALID = "upstream_invalid_response";
const UI_SESSION_SIGN_IN_REQUIRED = "sign_in_required";
const UI_SESSION_SIGN_IN_UNAVAILABLE = "sign_in_unavailable";
// The API also sends this value as error_code, from skyvern/forge/agent_functions.py.
const UI_SESSION_SIGN_IN_NOT_SUPPORTED = "sign_in_not_supported";
const UI_SESSION_OIDC_AUTHORIZATION_HEADER = "x-skyvern-oidc-authorization";

// Reaches the browser, so it names the variable to change but never the upstream address.
const UI_SESSION_FAILURE_DETAIL = {
  [UI_SESSION_NOT_CONFIGURED]:
    "The UI server has no organization API key, so it cannot mint a browser session. Set SKYVERN_API_KEY on the UI server.",
  [UI_SESSION_UPSTREAM_UNREACHABLE]:
    "The UI server could not reach the Skyvern API to mint a browser session. Check SKYVERN_API_BASE_URL on the UI server and its network path to the API.",
  [UI_SESSION_UPSTREAM_REJECTED]:
    "The Skyvern API rejected the UI server's organization API key. Check that SKYVERN_API_KEY on the UI server matches a valid key for this deployment.",
  [UI_SESSION_UPSTREAM_INVALID]:
    "The Skyvern API returned an unexpected response to the session-token request. Check that SKYVERN_API_BASE_URL points at the Skyvern API and not at a proxy or the UI itself.",
  [UI_SESSION_SIGN_IN_REQUIRED]: "Sign in before starting a UI session.",
  [UI_SESSION_SIGN_IN_UNAVAILABLE]:
    "Could not verify your sign-in. Retry shortly.",
  [UI_SESSION_SIGN_IN_NOT_SUPPORTED]:
    "The Skyvern API cannot verify sign-ins. Unset OIDC_ISSUER_URL on the UI server and put your own authentication in front of it, or run a Skyvern API build that verifies sign-in.",
};

// Keep the values in step with skyvern/cli/credential_placeholders.py.
const API_KEY_PLACEHOLDER = /^(PLACEHOLDER|YOUR_API_KEY|__.*PLACEHOLDER.*__)$/;

function usableApiKey(value) {
  const key = value?.trim();
  return key && !API_KEY_PLACEHOLDER.test(key) ? key : null;
}

function resolveOrganizationApiKey(env = process.env) {
  return (
    usableApiKey(env.SKYVERN_API_KEY) || usableApiKey(env.VITE_SKYVERN_API_KEY)
  );
}

function resolveOidcRuntimeConfig(env = process.env) {
  return {
    issuer_url: env.OIDC_ISSUER_URL?.trim() || "",
    client_id: env.OIDC_CLIENT_ID?.trim() || "",
    scopes: env.OIDC_SCOPES?.trim() || "openid profile",
  };
}

function resolvePostHogRuntimeConfig(env = process.env) {
  return {
    api_key: env.POSTHOG_KEY?.trim() || "",
    api_host: env.POSTHOG_HOST?.trim() || "",
  };
}

// Same values as Vite's server.allowedHosts: `.example.com` also covers its subdomains. An address counts as its host.
// A name that doesn't parse stays in the list, so a mistyped setting never counts as "not set".
function resolveAllowedHosts(env = process.env) {
  return (env.VITE_ALLOWED_HOSTS ?? "")
    .split(",")
    .map((name) => name.trim())
    .filter(Boolean)
    .map(
      (name) => parseHost(name.replace(/^https?:\/\//i, ""))?.hostname ?? name,
    );
}

function isLoopbackUrl(value) {
  try {
    return LOOPBACK_HOSTNAMES.has(new URL(value).hostname);
  } catch {
    return false;
  }
}

function formatApiBaseUrlForLogging(value) {
  try {
    const url = new URL(value);
    url.username = "";
    url.password = "";
    url.search = "";
    url.hash = "";
    return url.toString();
  } catch {
    return "<invalid upstream URL>";
  }
}

function resolveServerApiBaseUrl(
  env = process.env,
  { isContainerized = existsSync("/.dockerenv") } = {},
) {
  const serverApiBaseUrl = env.SKYVERN_API_BASE_URL?.trim();
  if (serverApiBaseUrl) {
    return serverApiBaseUrl;
  }

  const browserApiBaseUrl =
    env.VITE_API_BASE_URL?.trim() || DEFAULT_API_BASE_URL;
  if (isContainerized && isLoopbackUrl(browserApiBaseUrl)) {
    return COMPOSE_API_BASE_URL;
  }
  return browserApiBaseUrl;
}

function loadEnvironmentFile(env, envFilePath) {
  let contents;
  try {
    contents = readFileSync(envFilePath, "utf8");
  } catch (error) {
    if (error?.code === "ENOENT") {
      return;
    }
    throw error;
  }

  for (const [key, value] of Object.entries(parseEnv(contents))) {
    if (!Object.hasOwn(env, key)) {
      env[key] = value;
    }
  }
}

function resolveLocalServerConfiguration({
  env = process.env,
  envFilePath = fileURLToPath(new URL(".env", import.meta.url)),
} = {}) {
  loadEnvironmentFile(env, envFilePath);
  return {
    apiBaseUrl: resolveServerApiBaseUrl(env),
    organizationApiKey: resolveOrganizationApiKey(env),
    oidcConfig: resolveOidcRuntimeConfig(env),
    postHogConfig: resolvePostHogRuntimeConfig(env),
    allowedHosts: resolveAllowedHosts(env),
  };
}

function sendJson(response, statusCode, payload) {
  const body = JSON.stringify(payload);
  response.writeHead(statusCode, {
    "cache-control": "no-store",
    "content-length": Buffer.byteLength(body),
    "content-type": "application/json; charset=utf-8",
  });
  response.end(body);
}

function createRuntimeConfigHandler(config) {
  return async (request, response) => {
    if (request.method !== "GET") {
      sendJson(response, 405, { detail: "Method not allowed" });
      return;
    }
    sendJson(response, 200, config);
  };
}

// Distinct label so the nonce key is a one-way derivation and never doubles as the organization key.
const UI_SESSION_NONCE_KEY_LABEL = "skyvern.ui-session.nonce.v1";

function createUiSessionNonceManager(secret) {
  // Every replica must derive the same key: the nonce is issued by whichever pod served the HTML and
  // validated by whichever pod handles the mint, and the Service has no session affinity. A
  // per-process random key 403s that legitimate cross-pod pair, including during a rolling update.
  const signingKey = secret
    ? createHmac("sha256", String(secret))
        .update(UI_SESSION_NONCE_KEY_LABEL)
        .digest()
    : randomBytes(32);

  return {
    issue() {
      const nonce = randomBytes(32).toString("base64url");
      const signature = createHmac("sha256", signingKey)
        .update(nonce)
        .digest("base64url");
      return `${nonce}.${signature}`;
    },
    validate(value) {
      if (typeof value !== "string") {
        return false;
      }
      const separator = value.indexOf(".");
      if (separator < 1) {
        return false;
      }
      const nonce = value.slice(0, separator);
      const signature = Buffer.from(value.slice(separator + 1), "base64url");
      const expected = createHmac("sha256", signingKey).update(nonce).digest();
      return (
        signature.length === expected.length &&
        timingSafeEqual(signature, expected)
      );
    },
  };
}

function issueUiSessionNonceCookie(
  request,
  response,
  nonceManager,
  acceptsHost = () => true,
) {
  if (
    request.method !== "GET" ||
    !request.headers.accept
      ?.split(",")
      .some((value) => value.trim().toLowerCase().startsWith("text/html")) ||
    !acceptsHost(request)
  ) {
    return;
  }
  response.setHeader(
    "set-cookie",
    `${UI_SESSION_NONCE_COOKIE}=${nonceManager.issue()}; Path=/ui-session; HttpOnly; SameSite=Strict`,
  );
}

function getCookie(request, name) {
  for (const part of request.headers.cookie?.split(";") ?? []) {
    const separator = part.indexOf("=");
    if (separator > 0 && part.slice(0, separator).trim() === name) {
      return part.slice(separator + 1).trim();
    }
  }
  return null;
}

function parseHost(host) {
  if (!host) {
    return null;
  }
  try {
    return new URL(`http://${host}`);
  } catch {
    return null;
  }
}

// localhost and an IP address can only mean this server. A name can also belong to another website.
function isAllowedHostname(hostname, allowedHosts) {
  return (
    isIP(hostname.replace(/^\[|\]$/g, "")) !== 0 ||
    [".localhost", ...allowedHosts].some((allowed) =>
      allowed.startsWith(".")
        ? `.${hostname}`.endsWith(allowed)
        : hostname === allowed,
    )
  );
}

// Until VITE_ALLOWED_HOSTS is set, every name works, so an existing install keeps its own name after an update.
function createHostCheck({ allowedHosts, logger }) {
  let hasWarned = false;
  return (request) => {
    const hostname = parseHost(request.headers.host)?.hostname;
    if (hostname && isAllowedHostname(hostname, allowedHosts)) {
      return true;
    }
    if (allowedHosts.length > 0) {
      return false;
    }
    if (hostname && !hasWarned) {
      hasWarned = true;
      logger.warn(
        `A browser opened this server as ${hostname}. Set VITE_ALLOWED_HOSTS to the names you use, ` +
          "separated by commas, and the server starts UI sessions under no other name.",
      );
    }
    return true;
  };
}

// Hosts, not full origins: a TLS-terminating proxy that forwards plain HTTP without
// x-forwarded-proto makes every same-origin request look like a scheme mismatch.
function hasCrossSiteSignal(request) {
  const requestHost = parseHost(request.headers.host)?.host;
  for (const header of [request.headers.origin, request.headers.referer]) {
    if (!header) {
      continue;
    }
    try {
      if (!requestHost || new URL(header).host !== requestHost) {
        return true;
      }
    } catch {
      return true;
    }
  }
  return false;
}

// Sec-Fetch-Site is computed by the browser and cannot be set by page script, so it survives
// proxies that rewrite Host. The header comparison below cannot, so it is only the fallback
// for clients that omit Sec-Fetch-Site.
function isCrossSiteRequest(request) {
  const secFetchSite = request.headers["sec-fetch-site"];
  if (secFetchSite) {
    return secFetchSite !== "same-origin";
  }
  return hasCrossSiteSignal(request);
}

function isUiSessionResponse(value) {
  return (
    value !== null &&
    typeof value === "object" &&
    typeof value.token === "string" &&
    value.token.length > 0 &&
    typeof value.expires_at === "number" &&
    Number.isFinite(value.expires_at) &&
    value.expires_at * 1000 > Date.now()
  );
}

function getBearerAuthorization(request) {
  const authorization =
    request.headers[UI_SESSION_OIDC_AUTHORIZATION_HEADER]?.trim();
  return authorization && /^bearer\s+\S/i.test(authorization)
    ? authorization
    : null;
}

function mintFailure(reason) {
  const error = new Error(reason);
  error.reason = reason;
  return error;
}

function createUiSessionHandler({
  apiBaseUrl,
  organizationApiKey,
  fetchImpl = fetch,
  logger = console,
  requestTimeoutMs = UI_SESSION_REQUEST_TIMEOUT_MS,
  nonceManager = createUiSessionNonceManager(organizationApiKey),
  requireSignIn = false,
} = {}) {
  let cachedUiSession = null;
  const loggedMintFailures = new Set();
  let mintInFlight = null;

  // Never interpolate the upstream error: its message can echo back a credentialed upstream URL.
  const logMintFailureOnce = (reason) => {
    if (loggedMintFailures.has(reason)) {
      return;
    }
    loggedMintFailures.add(reason);
    const loggableApiBaseUrl = formatApiBaseUrlForLogging(apiBaseUrl);
    logger.error(
      `UI session minting failed against ${loggableApiBaseUrl} (${reason}): ${UI_SESSION_FAILURE_DETAIL[reason]} ` +
        "Set SKYVERN_API_BASE_URL to an API address the UI server itself can reach — the browser-facing " +
        "VITE_API_BASE_URL is often routed through an external load balancer that the UI server cannot use.",
    );
  };

  const mintUiSession = async (authorization) => {
    const abortController = new AbortController();
    const timeoutId = setTimeout(
      () => abortController.abort(),
      requestTimeoutMs,
    );
    try {
      let upstream;
      try {
        upstream = await fetchImpl(
          `${apiBaseUrl.replace(/\/+$/, "")}/ui-session`,
          {
            method: "POST",
            headers: {
              accept: "application/json",
              "x-api-key": organizationApiKey,
              ...(authorization ? { authorization } : {}),
            },
            signal: abortController.signal,
          },
        );
      } catch {
        throw mintFailure(UI_SESSION_UPSTREAM_UNREACHABLE);
      }
      if (authorization && upstream.status === 401) {
        const refusal = await upstream.json().catch(() => null);
        throw mintFailure(
          refusal?.error_code === UI_SESSION_SIGN_IN_NOT_SUPPORTED
            ? UI_SESSION_SIGN_IN_NOT_SUPPORTED
            : UI_SESSION_SIGN_IN_REQUIRED,
        );
      }
      if (authorization && upstream.status === 503) {
        throw mintFailure(UI_SESSION_SIGN_IN_UNAVAILABLE);
      }
      if (!upstream.ok) {
        throw mintFailure(UI_SESSION_UPSTREAM_REJECTED);
      }
      let payload;
      try {
        payload = await upstream.json();
      } catch {
        throw mintFailure(UI_SESSION_UPSTREAM_INVALID);
      }
      if (!isUiSessionResponse(payload)) {
        throw mintFailure(UI_SESSION_UPSTREAM_INVALID);
      }
      return {
        token: payload.token,
        expires_at: payload.expires_at,
      };
    } finally {
      clearTimeout(timeoutId);
    }
  };

  const getUiSession = async (bypassCache) => {
    if (
      !bypassCache &&
      cachedUiSession &&
      cachedUiSession.expires_at * 1000 - Date.now() >
        UI_SESSION_CACHE_EXPIRY_BUFFER_MS
    ) {
      return cachedUiSession;
    }
    if (!mintInFlight) {
      mintInFlight = mintUiSession()
        .then((payload) => {
          cachedUiSession = payload;
          return payload;
        })
        .finally(() => {
          mintInFlight = null;
        });
    }
    return await mintInFlight;
  };

  return async (request, response) => {
    if (request.method !== "GET") {
      sendJson(response, 405, { detail: "Method not allowed" });
      return;
    }
    const nonce = getCookie(request, UI_SESSION_NONCE_COOKIE);
    if (isCrossSiteRequest(request) || !nonceManager.validate(nonce)) {
      sendJson(response, 403, {
        detail: "Cross-site requests are not allowed",
      });
      return;
    }
    const bypassCache =
      request.headers["x-skyvern-ui-session-refresh"] === "auth-failure";
    // The nonce only proves a same-origin page load. With OIDC on, every mint must carry proof
    // that the API can verify, and the shared cache is never used.
    const authorization = requireSignIn
      ? getBearerAuthorization(request)
      : null;
    if (requireSignIn && !authorization) {
      sendJson(response, 401, {
        detail: UI_SESSION_FAILURE_DETAIL[UI_SESSION_SIGN_IN_REQUIRED],
        reason: UI_SESSION_SIGN_IN_REQUIRED,
      });
      return;
    }
    if (!organizationApiKey) {
      sendJson(response, 503, {
        detail: UI_SESSION_FAILURE_DETAIL[UI_SESSION_NOT_CONFIGURED],
        reason: UI_SESSION_NOT_CONFIGURED,
      });
      return;
    }

    try {
      sendJson(
        response,
        200,
        authorization
          ? await mintUiSession(authorization)
          : await getUiSession(bypassCache),
      );
    } catch (error) {
      const reason = UI_SESSION_FAILURE_DETAIL[error?.reason]
        ? error.reason
        : UI_SESSION_UPSTREAM_INVALID;
      if (
        reason === UI_SESSION_SIGN_IN_REQUIRED ||
        reason === UI_SESSION_SIGN_IN_NOT_SUPPORTED
      ) {
        sendJson(response, 401, {
          detail: UI_SESSION_FAILURE_DETAIL[reason],
          reason,
        });
        return;
      }
      if (reason === UI_SESSION_SIGN_IN_UNAVAILABLE) {
        sendJson(response, 503, {
          detail: UI_SESSION_FAILURE_DETAIL[reason],
          reason,
        });
        return;
      }
      logMintFailureOnce(reason);
      sendJson(response, 502, {
        detail: UI_SESSION_FAILURE_DETAIL[reason],
        reason,
      });
    }
  };
}

function createLocalServer({
  env = process.env,
  apiBaseUrl = resolveServerApiBaseUrl(env),
  organizationApiKey = resolveOrganizationApiKey(env),
  oidcConfig = resolveOidcRuntimeConfig(env),
  postHogConfig = resolvePostHogRuntimeConfig(env),
  allowedHosts = resolveAllowedHosts(env),
  fetchImpl = fetch,
  logger = console,
  requestTimeoutMs = UI_SESSION_REQUEST_TIMEOUT_MS,
} = {}) {
  const nonceManager = createUiSessionNonceManager(organizationApiKey);
  const serveUiSession = createUiSessionHandler({
    apiBaseUrl,
    organizationApiKey,
    fetchImpl,
    logger,
    requestTimeoutMs,
    nonceManager,
    requireSignIn: Boolean(oidcConfig.issuer_url),
  });
  const serveOidcRuntimeConfig = createRuntimeConfigHandler(oidcConfig);
  const servePostHogRuntimeConfig = createRuntimeConfigHandler(postHogConfig);
  const acceptsHost = createHostCheck({ allowedHosts, logger });

  return createServer(async (request, response) => {
    const requestUrl = new URL(request.url || "/", "http://localhost");
    if (requestUrl.pathname === "/oidc-config") {
      await serveOidcRuntimeConfig(request, response);
      return;
    }
    if (requestUrl.pathname === "/posthog-config") {
      await servePostHogRuntimeConfig(request, response);
      return;
    }
    if (requestUrl.pathname === "/ui-session") {
      if (!acceptsHost(request)) {
        sendJson(response, 403, {
          detail: `The UI server does not accept the host name ${request.headers.host}. Add it to VITE_ALLOWED_HOSTS on the UI server.`,
        });
        return;
      }
      await serveUiSession(request, response);
      return;
    }

    issueUiSessionNonceCookie(request, response, nonceManager, acceptsHost);
    await handler(request, response, {
      public: "dist",
      rewrites: [
        {
          source: "**",
          destination: "/index.html",
        },
      ],
    });
  });
}

function startLocalServer() {
  const {
    apiBaseUrl,
    organizationApiKey,
    oidcConfig,
    postHogConfig,
    allowedHosts,
  } = resolveLocalServerConfiguration();
  if (organizationApiKey) {
    console.log("UI session minting is configured");
  } else {
    console.error("UI session minting is disabled: no organization key found");
  }
  const server = createLocalServer({
    apiBaseUrl,
    organizationApiKey,
    oidcConfig,
    postHogConfig,
    allowedHosts,
  });
  server.listen(8080, async () => {
    console.log("Running at http://localhost:8080");
    try {
      await open("http://localhost:8080");
    } catch {
      // Expected to fail in Docker containers where no browser is available
    }
  });
}

const isMainModule =
  process.argv[1] !== undefined &&
  import.meta.url === pathToFileURL(process.argv[1]).href;

if (isMainModule) {
  startLocalServer();
}

export {
  createLocalServer,
  createRuntimeConfigHandler,
  createUiSessionHandler,
  createUiSessionNonceManager,
  issueUiSessionNonceCookie,
  resolveAllowedHosts,
  resolveLocalServerConfiguration,
  resolveOidcRuntimeConfig,
  resolvePostHogRuntimeConfig,
  resolveOrganizationApiKey,
  resolveServerApiBaseUrl,
  startLocalServer,
};
