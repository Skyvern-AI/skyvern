import {
  apiBaseUrl,
  artifactApiBaseUrl,
  getRuntimeApiKey,
  getRuntimeApiKeyExpiresAt,
  persistRuntimeApiKey,
  clearRuntimeApiKey,
  setRuntimeCredentialReady,
  whenRuntimeCredentialReady,
} from "@/util/env";
import { useAuthIssueStore } from "@/store/AuthIssueStore";
import { getErrorCode } from "@/util/getErrorDetail";
import axios, {
  AxiosError,
  AxiosHeaders,
  type AxiosResponse,
  type InternalAxiosRequestConfig,
} from "axios";
import { isForwardingAccessDenied } from "./emailForwarding";

type ApiVersion = "sans-api-v1" | "v1" | "v2";

const apiV1BaseUrl = apiBaseUrl;
const apiV2BaseUrl = apiBaseUrl.replace("v1", "v2");
const url = new URL(apiBaseUrl);
const pathname = url.pathname.replace("/api", "");
const apiSansApiV1BaseUrl = `${url.origin}${pathname}`;

const initialApiKey = getRuntimeApiKey();

export const POSTHOG_ATTRIBUTION_HEADER = "X-PostHog-Attribution";
const apiKeyHeader = initialApiKey ? { "X-API-Key": initialApiKey } : {};

const client = axios.create({
  baseURL: apiV1BaseUrl,
  headers: {
    "Content-Type": "application/json",
    "x-user-agent": "skyvern-ui",
    ...apiKeyHeader,
  },
});

const v2Client = axios.create({
  baseURL: apiV2BaseUrl,
  headers: {
    "Content-Type": "application/json",
    "x-user-agent": "skyvern-ui",
    ...apiKeyHeader,
  },
});

const clientSansApiV1 = axios.create({
  baseURL: apiSansApiV1BaseUrl,
  headers: {
    "Content-Type": "application/json",
    "x-user-agent": "skyvern-ui",
    ...apiKeyHeader,
  },
});

const artifactApiClient = axios.create({
  baseURL: artifactApiBaseUrl,
});

const clients = [client, v2Client, clientSansApiV1] as const;

type AttributionResolver = (
  authorization: string | undefined,
) => string | undefined;
let attributionResolver: AttributionResolver | undefined;

// Cloud supplies the ownership check; shared API code has no analytics dependency.
export function setPostHogAttributionResolver(
  resolver: AttributionResolver,
): void {
  attributionResolver = resolver;
  removeHeaderForAllClients(POSTHOG_ATTRIBUTION_HEADER);
}

export function getPostHogAttributionHeaders(
  authorization: string,
): Record<string, string> {
  try {
    const value = attributionResolver?.(authorization);
    return value ? { [POSTHOG_ATTRIBUTION_HEADER]: value } : {};
  } catch {
    return {};
  }
}

clients.forEach((instance) => {
  instance.interceptors.request.use((config) => {
    if (attributionResolver) {
      const authorization = config.headers.get("Authorization");
      const attribution = getPostHogAttributionHeaders(
        typeof authorization === "string" ? authorization : "",
      );
      config.headers.delete(POSTHOG_ATTRIBUTION_HEADER);
      if (attribution[POSTHOG_ATTRIBUTION_HEADER]) {
        config.headers.set(
          POSTHOG_ATTRIBUTION_HEADER,
          attribution[POSTHOG_ATTRIBUTION_HEADER],
        );
      }
    }
    return config;
  });
});

type UISessionResponse = {
  token: string;
  expires_at: number;
};

export type UISessionMintResult = {
  minted: boolean;
  retryable: boolean;
};

type UISessionRetryConfig = InternalAxiosRequestConfig & {
  uiSessionRetry?: boolean;
  signedOutRetry?: boolean;
};

// Must match SIGNED_OUT_DETAIL in cloud/core/authentication.py.
const SIGNED_OUT_DETAIL = "Session has been signed out";
let freshCredentialGetter: CredentialGetter | null = null;

// A sign-out on one device refuses every token the user minted before it, including the one
// another live session still has cached; that session retries once with a newly minted token.
// Clerk stamps iat in whole seconds and the API refuses iat <= its cutoff, so a token minted in the
// sign-out's own second is refused too. Waiting a second guarantees the new token's iat is past it.
const SIGNED_OUT_REMINT_DELAY_MS = 1_000;

export function setFreshCredentialGetter(getter: CredentialGetter | null) {
  freshCredentialGetter = getter;
}

const UI_SESSION_REQUEST_TIMEOUT_MS = 10_000;

let uiSessionEnabled = false;
let uiSessionEndpointConfirmed = false;
// "endpoint absent" is inferred from a 404 or a non-JSON 200, and an SPA catch-all or a proxy
// mid-rollout produces exactly that for an endpoint which does exist. Require a run of them before
// concluding the deployment has no mint endpoint, so one blip cannot disable refresh for the tab.
let uiSessionEndpointAbsentStreak = 0;
let uiSessionLatchReprobed = false;
const UI_SESSION_ENDPOINT_ABSENT_LIMIT = 3;
let uiSessionInitialization: Promise<void> | null = null;
let uiSessionRefresh: Promise<boolean> | null = null;
let uiSessionRefreshBypassesCache = false;
let uiSessionBearerGeneration = 0;
let uiSessionRefreshBearerGeneration: number | null = null;
let uiSessionRefreshTimer: ReturnType<typeof setTimeout> | null = null;
let uiSessionMintRetryable = true;
// Must not wait on the runtime credential: the mint is what that readiness waits for.
let uiSessionBearerGetter: CredentialGetter | null = null;
const UI_SESSION_SIGN_IN_REQUIRED = "sign_in_required";
const UI_SESSION_OIDC_AUTHORIZATION_HEADER = "x-skyvern-oidc-authorization";

export function setUiSessionBearerGetter(getter: CredentialGetter | null) {
  uiSessionBearerGetter = getter;
  uiSessionBearerGeneration += 1;
}

export function remintUiSession(): Promise<UISessionMintResult> {
  uiSessionEnabled = true;
  const remint = refreshUiSession(true).then((minted) => ({
    minted,
    retryable: !minted && uiSessionMintRetryable,
  }));
  setRuntimeCredentialReady(remint);
  return remint;
}

function isUiSessionResponse(value: unknown): value is UISessionResponse {
  if (!value || typeof value !== "object") {
    return false;
  }
  const candidate = value as Partial<UISessionResponse>;
  return (
    typeof candidate.token === "string" &&
    candidate.token.length > 0 &&
    typeof candidate.expires_at === "number" &&
    Number.isFinite(candidate.expires_at) &&
    candidate.expires_at * 1000 > Date.now()
  );
}

function scheduleUiSessionRefresh(expiresAt: number) {
  if (uiSessionRefreshTimer) {
    clearTimeout(uiSessionRefreshTimer);
  }
  const remainingLifetime = expiresAt * 1000 - Date.now();
  uiSessionRefreshTimer = setTimeout(
    () => {
      void refreshUiSession();
    },
    Math.max(0, remainingLifetime / 2),
  );
}

async function readUiSessionFailure(
  response: Response,
): Promise<{ detail?: string; reason?: string }> {
  try {
    const payload: unknown = await response.json();
    const reason =
      payload && typeof payload === "object" && "reason" in payload
        ? (payload as { reason?: unknown }).reason
        : undefined;
    return {
      detail: getResponseDetail(payload),
      reason: typeof reason === "string" ? reason : undefined,
    };
  } catch {
    return {};
  }
}

async function requestUiSession(bypassCache = false): Promise<boolean> {
  uiSessionMintRetryable = true;
  const abortController = new AbortController();
  const timeoutId = setTimeout(
    () => abortController.abort(),
    UI_SESSION_REQUEST_TIMEOUT_MS,
  );
  try {
    const bearer = uiSessionBearerGetter
      ? await uiSessionBearerGetter().catch(() => null)
      : null;
    const response = await fetch("/ui-session", {
      cache: "no-store",
      headers: {
        accept: "application/json",
        ...(bearer
          ? { [UI_SESSION_OIDC_AUTHORIZATION_HEADER]: `Bearer ${bearer}` }
          : {}),
        ...(bypassCache
          ? { "x-skyvern-ui-session-refresh": "auth-failure" }
          : {}),
      },
      signal: abortController.signal,
    });
    const contentType = response.headers.get("content-type") ?? "";
    const hasJsonContentType = contentType.includes("application/json");
    const endpointAbsent =
      response.status === 404 || (response.ok && !hasJsonContentType);
    if (!response.ok || !hasJsonContentType) {
      uiSessionMintRetryable =
        endpointAbsent ||
        response.status >= 500 ||
        response.status === 408 ||
        response.status === 429;
      if (!uiSessionEndpointConfirmed && endpointAbsent) {
        uiSessionEndpointAbsentStreak += 1;
        if (uiSessionEndpointAbsentStreak >= UI_SESSION_ENDPOINT_ABSENT_LIMIT) {
          uiSessionEnabled = false;
        }
      }
      // A deployment without the endpoint is not a misconfiguration; only a server that answered
      // and refused has something an operator can act on.
      if (!endpointAbsent && hasJsonContentType) {
        const failure = await readUiSessionFailure(response);
        // Expected before OIDC sign-in completes; the provider re-mints once a user exists.
        if (failure.reason !== UI_SESSION_SIGN_IN_REQUIRED) {
          useAuthIssueStore.getState().reportUiSessionFailure({
            statusCode: response.status,
            detail: failure.detail,
            reason: failure.reason,
          });
        }
      }
      return false;
    }
    const payload: unknown = await response.json();
    if (!isUiSessionResponse(payload)) {
      return false;
    }
    uiSessionEndpointConfirmed = true;
    uiSessionEndpointAbsentStreak = 0;
    useAuthIssueStore.getState().clearUiSessionFailure();
    setApiKeyHeader(payload.token, payload.expires_at);
    scheduleUiSessionRefresh(payload.expires_at);
    return true;
  } catch {
    return false;
  } finally {
    clearTimeout(timeoutId);
  }
}

async function refreshUiSession(bypassCache = false): Promise<boolean> {
  if (!uiSessionEnabled) {
    // A 401/403 is evidence the deployment does want a credential, so a latch set by ambiguous
    // absent-endpoint responses may have been wrong. Probe exactly once per page load, and only
    // lift the latch if that probe actually mints — re-enabling first would let a genuinely absent
    // endpoint be polled again on every later failure.
    if (!bypassCache || uiSessionLatchReprobed) {
      return false;
    }
    uiSessionLatchReprobed = true;
    const recovered = await requestUiSession(true);
    if (recovered) {
      uiSessionEnabled = true;
      uiSessionEndpointAbsentStreak = 0;
    }
    return recovered;
  }
  if (uiSessionRefresh) {
    if (
      bypassCache &&
      (!uiSessionRefreshBypassesCache ||
        uiSessionRefreshBearerGeneration !== uiSessionBearerGeneration)
    ) {
      await uiSessionRefresh;
      return await refreshUiSession(true);
    }
    return await uiSessionRefresh;
  }
  uiSessionRefreshBypassesCache = bypassCache;
  uiSessionRefreshBearerGeneration = uiSessionBearerGeneration;
  uiSessionRefresh = requestUiSession(bypassCache).finally(() => {
    uiSessionRefresh = null;
    uiSessionRefreshBypassesCache = false;
    uiSessionRefreshBearerGeneration = null;
  });
  return await uiSessionRefresh;
}

export function initializeUiSession(): Promise<void> {
  if (!uiSessionInitialization) {
    uiSessionEnabled = true;
    uiSessionInitialization = (async () => {
      const apiKey = getRuntimeApiKey();
      const expiresAt = getRuntimeApiKeyExpiresAt();
      if (apiKey && expiresAt && expiresAt * 1000 > Date.now()) {
        uiSessionEndpointConfirmed = true;
        scheduleUiSessionRefresh(expiresAt);
      } else {
        const initialized = await refreshUiSession();
        if (!initialized && uiSessionEnabled) {
          uiSessionInitialization = null;
        }
      }
    })();
    // Callers render before this settles, so hand the promise to the request layer rather
    // than letting the first wave of queries go out with no credential.
    setRuntimeCredentialReady(uiSessionInitialization.catch(() => undefined));
  }
  return uiSessionInitialization;
}

function getResponseDetail(data: unknown): string | undefined {
  if (data && typeof data === "object" && "detail" in data) {
    const detail = (data as { detail?: unknown }).detail;
    return typeof detail === "string" ? detail : undefined;
  }
  return undefined;
}

function getResponseErrorCode(data: unknown): string | undefined {
  if (data && typeof data === "object" && "detail" in data) {
    const detail = (data as { detail?: unknown }).detail;
    if (detail && typeof detail === "object") {
      const structuredDetail = detail as {
        code?: unknown;
        error_code?: unknown;
      };
      const errorCode = structuredDetail.error_code ?? structuredDetail.code;
      return typeof errorCode === "string" ? errorCode : undefined;
    }
  }
  return undefined;
}

// Must match _require_local_access in skyvern/forge/sdk/routes/internal_auth.py.
const LOCAL_ONLY_DETAILS = new Set([
  "Endpoint requires localhost access",
  "Endpoint only available in local env",
]);

// Some checks answer only callers on the backend's own machine, which no browser is when the backend runs in a
// container. This refusal says nothing about the API key.
export function isLocalOnlyRefusal(error: unknown): boolean {
  return (
    axios.isAxiosError(error) &&
    error.response?.status === 403 &&
    LOCAL_ONLY_DETAILS.has(getResponseDetail(error.response.data) ?? "")
  );
}

const NON_AUTH_FORBIDDEN_CODES = new Set([
  "ember_off",
  "organization_admin_required",
  "picker_owner_only",
  "picker_reconnect_required",
  "picker_token_too_broad",
]);

const HTML_RESPONSE_MESSAGE =
  "The API returned a web page instead of data. Check that /api and /v1 both reach the Skyvern backend.";

function isHtmlResponse(response: AxiosResponse): boolean {
  return /^\s*text\/html\b/i.test(
    String(response.headers["content-type"] ?? ""),
  );
}

clients.forEach((instance) => {
  instance.interceptors.response.use(
    (response) => {
      // The UI server answers any unknown path with its own index.html and status 200.
      if (isHtmlResponse(response)) {
        throw new AxiosError(
          HTML_RESPONSE_MESSAGE,
          AxiosError.ERR_BAD_RESPONSE,
          response.config,
          response.request,
          response,
        );
      }
      // Without this a single boot-race 403 pins the "requests are unauthorized" banner for the
      // life of the tab, long after the session token mints and every request succeeds.
      useAuthIssueStore.getState().clearAuthIssue();
      return response;
    },
    async (error) => {
      if (isForwardingAccessDenied(error) || isLocalOnlyRefusal(error)) {
        return Promise.reject(error);
      }
      if (axios.isAxiosError(error)) {
        const statusCode = error.response?.status;
        const detail = getResponseDetail(error.response?.data);
        const isNonAuthForbidden = NON_AUTH_FORBIDDEN_CODES.has(
          getResponseErrorCode(error.response?.data) ??
            getErrorCode(error) ??
            "",
        );
        const retryConfig = error.config as UISessionRetryConfig | undefined;
        if (
          statusCode === 403 &&
          detail === SIGNED_OUT_DETAIL &&
          retryConfig &&
          !retryConfig.signedOutRetry &&
          freshCredentialGetter
        ) {
          retryConfig.signedOutRetry = true;
          await new Promise((resolve) =>
            setTimeout(resolve, SIGNED_OUT_REMINT_DELAY_MS),
          );
          // A sign-out clears the getter; one during the wait or the mint must not install a token past its cutoff.
          const getFreshCredential = freshCredentialGetter;
          const credential = getFreshCredential
            ? await getFreshCredential().catch(() => null)
            : null;
          if (credential && freshCredentialGetter === getFreshCredential) {
            setAuthorizationHeader(credential);
            retryConfig.headers.set("Authorization", `Bearer ${credential}`);
            return await instance.request(retryConfig);
          }
        }
        if (
          (statusCode === 401 || (statusCode === 403 && !isNonAuthForbidden)) &&
          retryConfig &&
          !retryConfig.uiSessionRetry
        ) {
          retryConfig.uiSessionRetry = true;
          if (await refreshUiSession(true)) {
            const apiKey = getRuntimeApiKey();
            if (apiKey) {
              retryConfig.headers.set("X-API-Key", apiKey);
              return await instance.request(retryConfig);
            }
          }
        }
        const isAuthFailure =
          statusCode === 401 ||
          (statusCode === 403 && !isNonAuthForbidden) ||
          (statusCode === 404 && detail === "Organization not found");

        if (statusCode && isAuthFailure) {
          useAuthIssueStore.getState().reportAuthIssue({
            statusCode,
            detail,
            path: error.config?.url,
          });
        }
      }
      return Promise.reject(error);
    },
  );
});

function setHeaderForAllClients(header: string, value: string) {
  clients.forEach((instance) => {
    instance.defaults.headers.common[header] = value;
  });
}

function removeHeaderForAllClients(header: string) {
  clients.forEach((instance) => {
    // Axios stores headers at both `common` (shared across methods) and the
    // top-level defaults object (can be set by initial config spread). Delete
    // from both locations to ensure the header is fully removed.
    delete instance.defaults.headers.common[header];
    delete (instance.defaults.headers as Record<string, unknown>)[header];
  });
}

export function setAuthorizationHeader(token: string) {
  setHeaderForAllClients("Authorization", `Bearer ${token}`);
}

export function removeAuthorizationHeader() {
  removeHeaderForAllClients("Authorization");
}

export function setApiKeyHeader(apiKey: string, expiresAt?: number) {
  persistRuntimeApiKey(apiKey, expiresAt);
  setHeaderForAllClients("X-API-Key", apiKey);
}

export function removeApiKeyHeader({
  clearStoredKey = true,
}: {
  clearStoredKey?: boolean;
} = {}) {
  if (clearStoredKey) {
    clearRuntimeApiKey();
  }
  removeHeaderForAllClients("X-API-Key");
}

function getClientForVersion(version: ApiVersion) {
  switch (version) {
    case "sans-api-v1":
      return clientSansApiV1;
    case "v1":
      return client;
    case "v2":
      return v2Client;
    default: {
      throw new Error(`Unknown version: ${version}`);
    }
  }
}

async function getClient(
  credentialGetter: CredentialGetter | null,
  version: ApiVersion = "v1",
) {
  // Both auth headers are sent intentionally: Authorization (Bearer token from
  // the credential getter, e.g. Clerk) is used for user-session auth, while
  // X-API-Key is used for org-level API key auth. The backend accepts either
  // and gives precedence to the API key when both are present. Sending both
  // ensures requests succeed regardless of which auth method the org uses.
  if (credentialGetter) {
    const credential = await credentialGetter();
    if (credential) {
      setAuthorizationHeader(credential);
    } else {
      removeAuthorizationHeader();
    }
  } else {
    // A caller without its own getter must not clear a signed-in caller's shared default.
    // Sign-out removes the header explicitly through removeAuthorizationHeader().
    // Self-hosted has no other browser credential, so a request issued before the first mint
    // lands would go out unauthenticated and 403.
    await whenRuntimeCredentialReady();
  }

  const apiKey = getRuntimeApiKey();
  if (apiKey) {
    setHeaderForAllClients("X-API-Key", apiKey);
  } else {
    // Avoid mutating persisted keys here - just control request headers.
    removeApiKeyHeader({ clearStoredKey: false });
  }

  return getClientForVersion(version);
}

async function getClientWithFreshCredential(version: ApiVersion = "v1") {
  return await getClient(freshCredentialGetter, version);
}

async function getClientWithRequestHeaders(
  credentialGetter: CredentialGetter | null,
  version: ApiVersion = "v1",
) {
  const credential = credentialGetter ? await credentialGetter() : null;
  if (!credential) {
    await whenRuntimeCredentialReady();
  }
  const apiKey = getRuntimeApiKey();
  const headers = new AxiosHeaders();
  headers.set("Authorization", credential ? `Bearer ${credential}` : null);
  headers.set("X-API-Key", apiKey ?? null);
  return { client: getClientForVersion(version), headers };
}

export type CredentialGetter = () => Promise<string | null>;

// A keepalive request is the one kind the browser finishes after the page is gone; an Axios call
// started during page teardown is cancelled with it.
async function requestOnPageExit(
  url: string,
  method: "DELETE" | "PUT",
  body?: unknown,
): Promise<boolean> {
  const headers: Record<string, string> = { "x-user-agent": "skyvern-ui" };
  const authorization =
    clientSansApiV1.defaults.headers.common["Authorization"];
  if (typeof authorization === "string") {
    headers.Authorization = authorization;
  }
  const apiKey = getRuntimeApiKey();
  if (apiKey) {
    headers["X-API-Key"] = apiKey;
  }
  if (body !== undefined) {
    headers["Content-Type"] = "application/json";
  }
  try {
    const response = await fetch(url, {
      method,
      headers,
      body: JSON.stringify(body),
      keepalive: true,
    });
    return response.ok;
  } catch {
    return false;
  }
}

export function deleteUploadedFileOnPageExit(fileId: string): Promise<boolean> {
  return requestOnPageExit(
    `${apiSansApiV1BaseUrl}/files/${encodeURIComponent(fileId)}`,
    "DELETE",
  );
}

export async function putOnPageExit(
  path: string,
  body: unknown,
): Promise<void> {
  await requestOnPageExit(`${apiSansApiV1BaseUrl}${path}`, "PUT", body);
}

export {
  artifactApiClient,
  getClient,
  getClientWithFreshCredential,
  getClientWithRequestHeaders,
};
