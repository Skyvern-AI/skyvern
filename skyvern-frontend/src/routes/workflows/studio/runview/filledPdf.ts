import { isRecord } from "@/util/utils";

import {
  isTruncationMarker,
  TRUNCATION_MARKER_KEY,
} from "../../workflowRun/responseValueCaps";
import { isEmptyRunValue } from "../runProjections";
import { MASK } from "./blockCardPrompt";

function closedValue(value: unknown): unknown {
  return isEmptyRunValue(value) || isTruncationMarker(value) ? value : MASK;
}

function closedFields(fields: unknown, named: boolean): unknown {
  if (!isRecord(fields) || isTruncationMarker(fields)) {
    return closedValue(fields);
  }
  return Object.fromEntries(
    Object.entries(fields).map(([name, value], index) => [
      named || name === TRUNCATION_MARKER_KEY ? name : `Field ${index + 1}`,
      closedValue(value),
    ]),
  );
}

function closedList(list: unknown): unknown {
  return Array.isArray(list)
    ? list.map((item) =>
        isRecord(item) && "value" in item
          ? { ...item, value: closedValue(item.value) }
          : item,
      )
    : closedValue(list);
}

/** A PDF Fill block's output with dots in place of what the block wrote into its file. */
export function closedPdf(
  output: Record<string, unknown>,
): Record<string, unknown> {
  return {
    ...output,
    // Without form fields, the block names each field after the text beside it on the page.
    fields: closedFields(output.fields, output.fill_mode !== "flat_overlay"),
    skipped_fields: closedList(output.skipped_fields),
    overflowed_placements: closedList(output.overflowed_placements),
  };
}

/** The value itself, closed when it is a PDF Fill block's output. */
export function closeIfPdf(value: unknown): unknown {
  return isRecord(value) &&
    "fields" in value &&
    ("fill_mode" in value || "skipped_fields" in value)
    ? closedPdf(value)
    : value;
}

/** A value in which every filled PDF is closed, at any depth. */
export function withDots(value: unknown): unknown {
  if (Array.isArray(value)) return value.map(withDots);
  const part = closeIfPdf(value);
  if (part !== value || !isRecord(value)) return part;
  return Object.fromEntries(
    Object.entries(value).map(([key, item]) => [key, withDots(item)]),
  );
}

export function holdsDots(value: unknown): boolean {
  return (
    value === MASK ||
    (typeof value === "object" &&
      value !== null &&
      Object.values(value).some(holdsDots))
  );
}
