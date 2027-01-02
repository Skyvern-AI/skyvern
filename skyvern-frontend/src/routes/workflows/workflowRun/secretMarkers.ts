import { isRecord } from "@/util/utils";
import type { WorkflowParameterSensitivity } from "../types/workflowTypes";

export function isSecretInput(
  parameter: { sensitivity?: WorkflowParameterSensitivity } | undefined,
): boolean {
  return (
    parameter?.sensitivity === "secret" || parameter?.sensitivity === "redacted"
  );
}

// Mirrors is_sensitive_workflow_parameter in skyvern/forge/sdk/workflow/models/parameter.py.
export const SECRET_PARAMETER_TYPES: ReadonlySet<string> = new Set([
  "aws_secret",
  "bitwarden_login_credential",
  "bitwarden_sensitive_information",
  "bitwarden_credit_card_data",
  "onepassword",
  "azure_vault_credential",
  "credential",
  "azure_secret",
]);
// REDACTED_ARTIFACT and REDACTED_SECRET_PLACEHOLDER on the backend; SCRUBBED_VALUE marks a value retention removed.
export const REDACTED_SECRET = "[REDACTED_SECRET]";
export const REDACTION_MARKERS: ReadonlySet<string> = new Set([
  "[redacted]",
  REDACTED_SECRET,
]);
export const SCRUBBED_VALUE = "[removed]";

// Backend masks: mask_secrets_in_data's "*****", the REDACTED_SECRET placeholder and its path and withheld
// variants, WORKFLOW_SECRET_MASK, registered secret ids, and the unresolved secret_response_paths body.
const MASK_SUBSTRINGS = [
  "*****",
  "REDACTED_SECRET",
  "<redacted otp value>",
  "<redacted input value>",
];
const MASK_EXACT: ReadonlySet<string> = new Set([
  ...REDACTION_MARKERS,
  "[REDACTED]",
]);
export const SECRET_ID_PATTERN = /placeholder_[A-Za-z0-9]{4}/;
const UNRESOLVED_SECRET_BODY_PREFIX = "<response body redacted";
// The backend's MIN_SECRET_LENGTH: a shorter input value only counts when it is the whole string.
const MIN_EMBEDDED_SECRET_LENGTH = 4;

export function sensitiveValueLeaves(value: unknown): Array<string> {
  if (value === null || value === undefined || typeof value === "boolean") {
    return [];
  }
  if (typeof value === "string") {
    return value && value !== SCRUBBED_VALUE && !MASK_EXACT.has(value)
      ? [value]
      : [];
  }
  if (typeof value === "number") return [String(value)];
  if (Array.isArray(value)) return value.flatMap(sensitiveValueLeaves);
  if (isRecord(value))
    return Object.values(value).flatMap(sensitiveValueLeaves);
  return [];
}

function isMaskedText(text: string, sensitiveLeaves: ReadonlyArray<string>) {
  return (
    MASK_EXACT.has(text) ||
    text.startsWith(SCRUBBED_VALUE) ||
    text.startsWith(UNRESOLVED_SECRET_BODY_PREFIX) ||
    SECRET_ID_PATTERN.test(text) ||
    MASK_SUBSTRINGS.some((marker) => text.includes(marker)) ||
    sensitiveLeaves.some((leaf) =>
      leaf.length >= MIN_EMBEDDED_SECRET_LENGTH
        ? text.includes(leaf)
        : text === leaf,
    )
  );
}

export function isMaskedValue(
  value: unknown,
  sensitiveLeaves: ReadonlyArray<string> = [],
): boolean {
  if (typeof value === "string") return isMaskedText(value, sensitiveLeaves);
  if (typeof value === "number") {
    return isMaskedText(String(value), sensitiveLeaves);
  }
  if (Array.isArray(value)) {
    return value.some((item) => isMaskedValue(item, sensitiveLeaves));
  }
  if (isRecord(value)) {
    return Object.entries(value).some(
      ([key, item]) =>
        isMaskedText(key, sensitiveLeaves) ||
        isMaskedValue(item, sensitiveLeaves),
    );
  }
  return false;
}
