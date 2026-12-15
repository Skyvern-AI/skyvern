import { fetchDrivePickerToken } from "@/api/drivePickerToken";
import { isTemplateExpression } from "@/util/googleSheetsUrl";

function readEnv(value: string | undefined): string {
  return value?.trim() ?? "";
}

// Empty until a picker browser key exists in the same Google Cloud project as the OAuth client.
const drivePickerConfig = {
  apiKey: readEnv(import.meta.env.VITE_GOOGLE_PICKER_API_KEY),
  clientId: readEnv(import.meta.env.VITE_GOOGLE_PICKER_CLIENT_ID),
  appId: readEnv(import.meta.env.VITE_GOOGLE_PICKER_APP_ID),
};

const drivePickerConfigured = Boolean(
  drivePickerConfig.apiKey &&
  drivePickerConfig.clientId &&
  drivePickerConfig.appId,
);

const drivePickerUnavailableReason: string | null = drivePickerConfigured
  ? null
  : "Not set up yet: this environment has no Google picker key.";

// Publish-to-web Doc links (/document/d/e/<public-id>) are not Drive file ids.
const DRIVE_ID_IN_URL =
  /\/(?:file|document|spreadsheets|presentation)\/(?:u\/\d+\/)?d\/(?!e(?:\/|$))([A-Za-z0-9_-]+)|\/folders\/([A-Za-z0-9_-]+)/;
const BARE_DRIVE_ID = /^[A-Za-z0-9_-]{20,}$/;
const DRIVE_LINK_HOSTS = new Set(["drive.google.com", "docs.google.com"]);
const DRIVE_RESOURCE_KEY = /^[A-Za-z0-9_-]+$/;

function driveLinkUrl(value: string): URL | null {
  let url: URL;
  try {
    url = new URL(value.trim());
  } catch {
    return null;
  }
  return url.protocol === "https:" && DRIVE_LINK_HOSTS.has(url.hostname)
    ? url
    : null;
}

function driveIdFromValue(value: string): string | null {
  const trimmed = value.trim();
  if (!trimmed || isTemplateExpression(trimmed)) return null;
  if (BARE_DRIVE_ID.test(trimmed)) return trimmed;
  // As on the server, a link counts only on an https Drive host, so a redirect that embeds a Drive path does not.
  const url = driveLinkUrl(trimmed);
  if (!url) return null;
  const match = url.pathname.match(DRIVE_ID_IN_URL);
  const pathId = match?.[1] ?? match?.[2];
  if (pathId) return pathId;
  // Older share links carry the ID as a query parameter (https://drive.google.com/open?id=<id>).
  const ids = url.searchParams.getAll("id");
  const [queryId] = ids;
  return ids.length === 1 && queryId && BARE_DRIVE_ID.test(queryId)
    ? queryId
    : null;
}

// A link-shared item can only be read with its resource key, so a link carrying one is looked up whole.
function driveItemReference(value: string): string | null {
  const id = driveIdFromValue(value);
  if (!id) return null;
  const url = driveLinkUrl(value);
  if (!url) return id;
  const keys = [
    ...url.searchParams.getAll("resourcekey"),
    ...url.searchParams.getAll("resourceKey"),
  ];
  const [key] = keys;
  if (keys.length !== 1 || !key || !DRIVE_RESOURCE_KEY.test(key)) return id;
  const idParam = DRIVE_ID_IN_URL.test(url.pathname) ? "" : `id=${id}&`;
  return `${url.origin}${url.pathname}?${idParam}resourcekey=${key}`;
}

// The item route takes the ID in its path and the resource key in a header, so the key stays out of URL logs.
function driveItemRequest(
  reference: string,
): { id: string; resourceKey: string | null } | null {
  const id = driveIdFromValue(reference);
  if (!id) return null;
  return {
    id,
    resourceKey:
      driveLinkUrl(reference)?.searchParams.get("resourcekey") ?? null,
  };
}

export {
  drivePickerConfig,
  drivePickerConfigured,
  drivePickerUnavailableReason,
  fetchDrivePickerToken,
  driveIdFromValue,
  driveItemReference,
  driveItemRequest,
};
