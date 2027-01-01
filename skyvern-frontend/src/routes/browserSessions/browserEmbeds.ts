import { isAxiosError } from "axios";
import { runsApiBaseUrl } from "@/util/env";

export type BrowserEmbed = {
  browser_embed_id: string;
  parent_origin: string;
  allowed_browsing_hosts: string[];
  allow_file_uploads: boolean;
  max_open_browsers: number;
  browser_minutes: number;
};

export const browserEmbedsBaseUrl =
  runsApiBaseUrl.replace(/\/$/, "") + "/browser_embeds";
export const embedQueryKey = ["browser_embeds"];
export const embedAllow = "clipboard-read; clipboard-write";

export function embedFrame(id: string) {
  const src = `${browserEmbedsBaseUrl}/${encodeURIComponent(id)}/view`;
  return {
    src,
    line: `<iframe src="${src}" title="Browser" style="width:100%;height:800px;border:0" allow="${embedAllow}"></iframe>`,
  };
}

function parseAddress(value: string) {
  const address = value.trim();
  const bare = address.replace(/^https?:\/\//i, "");
  const authority = bare.split(/[/?#]/, 1)[0];
  if (
    !authority ||
    /[\\\s@]/.test(authority) ||
    authority.endsWith(":") ||
    /[\\\r\n\t]/.test(address)
  )
    return null;
  try {
    const url = new URL(bare === address ? "https://" + address : address);
    return url;
  } catch {
    return null;
  }
}

function validHost(host: string, minLabels = 2) {
  const labels = host.split(".");
  return (
    host.length <= 253 &&
    labels.length >= minLabels &&
    labels.every((label) =>
      /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/i.test(label),
    )
  );
}

export function parentOrigin(value: string) {
  const url = parseAddress(value);
  if (!url) return null;
  if (
    url.protocol === "http:" &&
    !/^http:\/\/(localhost|127\.0\.0\.1)(:\d+)?([/?#]|$)/i.test(value.trim())
  )
    return null;
  if (!url.hostname.startsWith("[") && !validHost(url.hostname, 1)) return null;
  return url.origin;
}

export function browsingHosts(value: string) {
  const hosts: string[] = [];
  for (const part of value.split(/[,\n]/)) {
    const address = part.trim();
    if (!address) continue;
    const host = parseAddress(address)?.hostname.replace(/\.+$/, "");
    if (!host || !validHost(host.replace(/^\*\./, "")))
      return { hosts, wrong: address };
    hosts.push(host);
  }
  return { hosts };
}

export function embedError(error: unknown) {
  if (isAxiosError(error)) {
    const detail = error.response?.data?.detail;
    const reason = Array.isArray(detail)
      ? detail[0]?.msg
      : (detail?.message ?? detail);
    if (typeof reason === "string" && reason.trim()) {
      return reason
        .replace(/^Value error, /, "")
        .replace(/parent_origin/g, "Your website's address")
        .replace(/allowed_browsing_hosts/g, "Websites people may open");
    }
    if (error.response?.status === 403)
      return "You don't have permission to manage browser embeds.";
  }
  return "We couldn't save this change. Try again.";
}
