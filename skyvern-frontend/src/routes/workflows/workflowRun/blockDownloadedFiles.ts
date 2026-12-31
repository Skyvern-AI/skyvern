import {
  artifactIdFromContentUrl,
  expiryFromSignedUrl,
} from "@/api/artifactUrls";
import type { DownloadedFileInfo } from "@/api/types";

// The workflow-run-level downloaded_file_urls is regenerated with fresh
// presigned URLs on every API fetch, while a block's output.downloaded_file_urls
// was persisted at execution time and will expire after PRESIGNED_URL_EXPIRATION.
// For runs older than that TTL we swap each block URL for the matching run-level
// one (keyed by the URL path before the signed query string), falling back to
// the original if no match is found.
function urlKey(url: string): string {
  return url.split("?")[0] ?? url;
}

/**
 * Best-effort filename for a downloaded-file URL.
 *
 * Two URL shapes are in the wild:
 *   1. Short signed artifact URLs introduced in SKY-8861, of shape
 *      ``/v1/artifacts/{id}/content?artifact_name=foo.pdf&...``. The path
 *      basename is always ``content``; the real filename is in the query
 *      parameter.
 *   2. Legacy S3 presigned URLs, of shape
 *      ``https://skyvern-uploads.s3.amazonaws.com/downloads/.../foo.pdf?...``.
 *      The path basename *is* the filename, but it may be percent-encoded
 *      for filenames containing spaces / unicode.
 */
function filenameForDownloadedFileUrl(url: string): string {
  const fallback = "download";
  let parsed: URL;
  try {
    parsed = new URL(url);
  } catch {
    return fallback;
  }
  // searchParams.get auto-decodes percent-encoding, so non-ASCII
  // artifact_name values round-trip without an explicit decodeURIComponent.
  const fromQuery = parsed.searchParams.get("artifact_name");
  if (fromQuery) {
    return fromQuery;
  }
  const last = parsed.pathname.split("/").pop();
  if (!last || last === "content") {
    return fallback;
  }
  try {
    return decodeURIComponent(last);
  } catch {
    return last;
  }
}

/**
 * Pick the filename for a downloaded-file URL, preferring the rich
 * ``downloaded_files`` map (carries the filename directly from the artifact
 * row) and falling back to URL parsing when the entry is missing.
 *
 * The map should be keyed by URL — callers typically iterate
 * ``workflowRun.downloaded_files`` once to build it.
 */
function pickDownloadedFileFilename(
  url: string,
  filenameByUrl: ReadonlyMap<string, string>,
): string {
  return filenameByUrl.get(url) ?? filenameForDownloadedFileUrl(url);
}

function getBlockDownloadedFileUrls(
  blockOutput: object | Array<unknown> | string | null | undefined,
  freshFallbackUrls: ReadonlyArray<string>,
): Array<string> {
  if (
    !blockOutput ||
    typeof blockOutput !== "object" ||
    Array.isArray(blockOutput) ||
    !("downloaded_file_urls" in blockOutput) ||
    !Array.isArray(
      (blockOutput as Record<string, unknown>).downloaded_file_urls,
    )
  ) {
    return [];
  }

  const blockUrls = (
    (blockOutput as Record<string, unknown>)
      .downloaded_file_urls as Array<unknown>
  ).filter((url): url is string => typeof url === "string");

  if (blockUrls.length === 0) {
    return [];
  }

  const freshByPath = new Map<string, string>();
  for (const url of freshFallbackUrls) {
    freshByPath.set(urlKey(url), url);
  }

  return blockUrls.map((url) => freshByPath.get(urlKey(url)) ?? url);
}

function isRunDownloadFallbackUrl(url: string): boolean {
  return artifactIdFromContentUrl(url)?.startsWith("s3-download-") ?? false;
}

function isLegacyS3DownloadUrl(url: string): boolean {
  try {
    const { protocol, hostname, searchParams } = new URL(url);
    return (
      protocol === "https:" &&
      /(^|\.)s3(?:[.-][a-z0-9]+)*\.amazonaws\.com(?:\.cn)?$/i.test(hostname) &&
      (searchParams.has("X-Amz-Signature") || searchParams.has("Signature"))
    );
  } catch {
    return false;
  }
}

function matchingRunDownloadUrl(
  file: DownloadedFileInfo | undefined,
  files: ReadonlyArray<DownloadedFileInfo>,
): string | null {
  if (!file) {
    return null;
  }
  const matches = files.filter((candidate) => {
    if (file.artifact_id) {
      return candidate.artifact_id === file.artifact_id;
    }
    return (
      file.filename !== null &&
      candidate.filename === file.filename &&
      candidate.file_size === file.file_size &&
      (file.checksum
        ? candidate.checksum === file.checksum
        : file.modified_at !== null &&
          candidate.modified_at === file.modified_at)
    );
  });
  return matches.length === 1 ? (matches[0]?.url ?? null) : null;
}

function unexpiredRunDownloadUrl(url: string | null): string | null {
  const expiry = expiryFromSignedUrl(url);
  return expiry === null || expiry * 1000 > Date.now() ? url : null;
}

function runDownloadRefresh(
  url: string,
  file: DownloadedFileInfo | undefined,
  refetch: () => Promise<{
    data?: { downloaded_files: DownloadedFileInfo[] | null };
    isError: boolean;
  }>,
  renewFallback?: (url: string) => Promise<string>,
): (() => Promise<string | null>) | undefined {
  if (!isRunDownloadFallbackUrl(url)) {
    return undefined;
  }
  return async () => {
    if (!file && renewFallback) {
      return unexpiredRunDownloadUrl(await renewFallback(url));
    }
    const result = await refetch().catch(() => null);
    const data = result && !result.isError ? result.data : undefined;
    const files = data?.downloaded_files ?? [];
    const refreshed = matchingRunDownloadUrl(file, files);
    // An incomplete run listing cannot prove that an object is gone.
    return (
      unexpiredRunDownloadUrl(refreshed) ??
      unexpiredRunDownloadUrl(renewFallback ? await renewFallback(url) : url)
    );
  };
}

export {
  filenameForDownloadedFileUrl,
  getBlockDownloadedFileUrls,
  isLegacyS3DownloadUrl,
  isRunDownloadFallbackUrl,
  matchingRunDownloadUrl,
  pickDownloadedFileFilename,
  runDownloadRefresh,
  unexpiredRunDownloadUrl,
  urlKey,
};
