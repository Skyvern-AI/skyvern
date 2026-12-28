import { isAxiosError } from "axios";
import type { AuthenticatorApp } from "./authenticatorApps";

type AuthenticatorErrorCode =
  | "no_code_secret"
  | "unsupported_totp_config"
  | "enterprise_required"
  | "invalid_authenticator_key"
  | "unknown";

type AuthenticatorSaveError = {
  code: AuthenticatorErrorCode;
  message: string;
  vendor?: string;
};

type StructuredErrorDetail = {
  error_code?: unknown;
  message?: unknown;
  vendor?: unknown;
};

const EXACT_ERROR_CODE_MAP: Record<string, AuthenticatorErrorCode> = {
  authenticator_no_code_secret: "no_code_secret",
  authenticator_totp_config_unsupported: "unsupported_totp_config",
  authenticator_feature_restricted: "enterprise_required",
  invalid_authenticator_key: "invalid_authenticator_key",
  authenticator_key_required: "invalid_authenticator_key",
};

const PUSH_ONLY_MESSAGE =
  "This QR code only sets up push approvals, and Skyvern can't answer those.";

const INVALID_KEY_MESSAGE =
  "Invalid setup key. Paste the raw Base32 setup key or full otpauth:// URI from the website's 2FA setup screen.";
const UNSUPPORTED_TOTP_CONFIG_MESSAGE =
  "We recognized this as an authenticator setup QR, but its code configuration is malformed or unsupported. Use a standard setup key or otpauth:// URI instead.";

function enterpriseMessage(): string {
  return "This authenticator requires a Skyvern enterprise plan.";
}

function classifyCode(rawCode: string): AuthenticatorErrorCode | null {
  const code = rawCode.toLowerCase();
  const exactCode = EXACT_ERROR_CODE_MAP[code];
  if (exactCode) {
    return exactCode;
  }
  return rawCode ? "unknown" : null;
}

function resolveMessage(
  code: AuthenticatorErrorCode,
  backendMessage: string | undefined,
  app?: AuthenticatorApp,
): string {
  switch (code) {
    case "no_code_secret": {
      return app
        ? `${PUSH_ONLY_MESSAGE} On the ${app.name} setup page, pick ${app.step}.`
        : `${PUSH_ONLY_MESSAGE} Get a setup key from the website instead.`;
    }
    case "unsupported_totp_config":
      return backendMessage?.trim() || UNSUPPORTED_TOTP_CONFIG_MESSAGE;
    case "enterprise_required":
      return enterpriseMessage();
    case "invalid_authenticator_key":
      return backendMessage?.trim() || INVALID_KEY_MESSAGE;
    case "unknown":
      return backendMessage?.trim() || INVALID_KEY_MESSAGE;
  }
}

function setupKeyMessage(message: string) {
  return message
    .trim()
    .replace(
      /^authenticator key is required\.$/i,
      "Paste the setup key to save.",
    )
    .replace(/authenticator key/gi, "setup key");
}

function fromStructuredDetail(
  detail: StructuredErrorDetail,
  apps: readonly AuthenticatorApp[],
): AuthenticatorSaveError | null {
  const rawCode =
    typeof detail.error_code === "string" ? detail.error_code : "";
  const backendMessage =
    typeof detail.message === "string"
      ? setupKeyMessage(detail.message)
      : undefined;
  const vendor = typeof detail.vendor === "string" ? detail.vendor : undefined;
  const code = classifyCode(rawCode);
  if (!code) {
    if (backendMessage && /authenticator|setup key/i.test(backendMessage)) {
      return { code: "unknown", message: backendMessage.trim(), vendor };
    }
    return null;
  }
  const app = apps.find(({ id }) => id === vendor?.toLowerCase());
  return {
    code,
    message: resolveMessage(code, backendMessage, app),
    vendor,
  };
}

function fromStringDetail(detail: string): AuthenticatorSaveError | null {
  const trimmed = detail.trim();
  if (!/authenticator key|setup key/i.test(trimmed)) {
    return null;
  }
  const code: AuthenticatorErrorCode = /invalid/i.test(trimmed)
    ? "invalid_authenticator_key"
    : "unknown";
  return { code, message: setupKeyMessage(trimmed) };
}

function getErrorDetail(error: unknown): unknown {
  if (isAxiosError<{ detail?: unknown }>(error)) {
    return error.response?.data?.detail;
  }
  return undefined;
}

/**
 * Extracts authenticator-specific user-facing error info from Axios failures, including legacy string details and structured `{ error_code, message, vendor? }` details.
 * Returns null when the error is not an authenticator setup failure so callers can fall back to generic toast handling.
 */
function getAuthenticatorSaveError(
  error: unknown,
  apps: readonly AuthenticatorApp[] = [],
): AuthenticatorSaveError | null {
  const detail = getErrorDetail(error);
  if (typeof detail === "string") {
    return fromStringDetail(detail);
  }
  if (detail && typeof detail === "object") {
    return fromStructuredDetail(detail as StructuredErrorDetail, apps);
  }
  return null;
}

/**
 * Extracts a plain user-facing string from an Axios error for toast copy,
 * normalizing both the legacy string `detail` and the structured object
 * `detail` shapes. Returns null when no detail is present.
 */
function getCredentialErrorMessage(error: unknown): string | null {
  const detail = getErrorDetail(error);
  if (typeof detail === "string") {
    return detail.trim() || null;
  }
  if (detail && typeof detail === "object") {
    const message = (detail as StructuredErrorDetail).message;
    if (typeof message === "string" && message.trim()) {
      return message.trim();
    }
  }
  return null;
}

export { getAuthenticatorSaveError, getCredentialErrorMessage };
export type { AuthenticatorSaveError, AuthenticatorErrorCode };
