export const SECRET_HEADER_MASK = "***";

export function isMaskedHeaders(
  headers: Record<string, unknown> | null | undefined,
): boolean {
  if (!headers) {
    return false;
  }
  return Object.values(headers).some((value) => value === SECRET_HEADER_MASK);
}

export function parseHeaderJson(value: string): Record<string, string> {
  const parsed = JSON.parse(value);
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
    throw new Error("Headers must be a JSON object");
  }

  const headers: Record<string, string> = {};
  for (const [key, headerValue] of Object.entries(parsed)) {
    if (key && typeof key === "string") {
      headers[key] = String(headerValue);
    }
  }
  return headers;
}

export function blankMaskedHeaderValues(
  headers: Record<string, string> | null | undefined,
  keepMasked: (name: string) => boolean = () => false,
): { headers: Record<string, string> | null; blankedNames: Array<string> } {
  if (!headers) {
    return { headers: headers ?? null, blankedNames: [] };
  }
  const blankedNames: Array<string> = [];
  const result: Record<string, string> = {};
  for (const [name, value] of Object.entries(headers)) {
    const kept = value === SECRET_HEADER_MASK && keepMasked(name);
    // An edit of a hidden value can leave `***new` or `Bearer ***`.
    if (value.includes(SECRET_HEADER_MASK) && !kept) {
      blankedNames.push(name);
      result[name] = "";
    } else {
      result[name] = value;
    }
  }
  return { headers: result, blankedNames };
}
