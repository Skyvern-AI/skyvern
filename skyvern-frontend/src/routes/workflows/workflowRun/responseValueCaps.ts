import { isRecord } from "@/util/utils";

// Mirrors skyvern/forge/sdk/workflow/response_value_caps.py.
const TRUNCATION_REASON = "exceeded_max_run_response_value_size";
export const TRUNCATION_MARKER_KEY = "_truncated";
// The backend trims at most four levels deep, so a marker sits within a few levels of the root.
const MAX_CAP_SEARCH_DEPTH = 8;

export function isTruncationMarker(
  value: unknown,
): value is Record<string, unknown> {
  return (
    isRecord(value) &&
    value.truncated === true &&
    value.reason === TRUNCATION_REASON
  );
}

export function isCappedValue(value: unknown, depth: number = 0): boolean {
  if (depth > MAX_CAP_SEARCH_DEPTH || typeof value !== "object" || !value) {
    return false;
  }
  if (Array.isArray(value)) {
    return value.some((item) => isCappedValue(item, depth + 1));
  }
  return (
    isTruncationMarker(value) ||
    TRUNCATION_MARKER_KEY in value ||
    Object.values(value).some((item) => isCappedValue(item, depth + 1))
  );
}

// A marker without the counts stands for one value that was too large by itself.
function countBeforeCut(marker: unknown): number | null {
  return isTruncationMarker(marker) && typeof marker.original_count === "number"
    ? marker.original_count
    : null;
}

/** What the server kept of a list that it cut at its size limit, and how long the list was. */
export function keptItems(list: Array<unknown>): {
  items: Array<unknown>;
  total: number;
} {
  const total = countBeforeCut(list[list.length - 1]);
  return total === null
    ? { items: list, total: list.length }
    : { items: list.slice(0, -1), total };
}

/** The same for an object's fields. */
export function keptFields(record: Record<string, unknown>): {
  entries: Array<[string, unknown]>;
  total: number;
} {
  const { [TRUNCATION_MARKER_KEY]: marker, ...rest } = record;
  const total = countBeforeCut(marker);
  const entries = Object.entries(total === null ? record : rest);
  return { entries, total: total ?? entries.length };
}
