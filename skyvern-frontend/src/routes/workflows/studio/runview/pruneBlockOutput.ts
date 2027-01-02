import { isRecord } from "@/util/utils";

import { keptItems } from "../../workflowRun/responseValueCaps";
import { isEmptyRunValue } from "../runProjections";

// The Outputs Table view summarizes each block's output; the JSON view keeps
// everything. Task, HTTP, conditional and Google Sheets blocks are cut to a few
// named fields (a Sheets read to its row count); other blocks lose only empties.
// Loops and child runs are grouped per inner block, each by the same rules.

export type PrunedOutput = {
  rows: Array<[string, unknown]>;
  groups: Array<{ title: string; detail?: string; output: PrunedOutput }>;
};

type BlockTypeLookup = ReadonlyMap<string, string> | undefined;

export const TASK_SHAPED: ReadonlySet<string> = new Set([
  "task",
  "navigation",
  "extraction",
  "validation",
  "action",
  "login",
  "file_download",
  "computer_use",
]);
// The server adds these to what the code of a block returned when the block saved a file.
export const SAVED_FILE_KEYS: ReadonlySet<string> = new Set([
  "downloaded_files",
  "downloaded_file_urls",
  "downloaded_file_artifact_ids",
  "generated_file_artifact_ids",
]);
const TASK_KEYS = [
  "extracted_information",
  "failure_reason",
  "downloaded_files",
];
const HTTP_KEYS = ["status_code", "response_body"];
const DOWNLOADED_FILE_PLUMBING = new Set(["url", "checksum"]);

/** Drops empty object fields at any depth; array entries keep their positions. */
export function dropEmpties(value: unknown): unknown {
  if (Array.isArray(value)) {
    const items = value.map(dropEmpties);
    return items.every(isEmptyRunValue) ? [] : items;
  }
  if (isRecord(value)) {
    const kept: Record<string, unknown> = {};
    for (const [key, entry] of Object.entries(value)) {
      const pruned = dropEmpties(entry);
      if (!isEmptyRunValue(pruned)) {
        kept[key] = pruned;
      }
    }
    return kept;
  }
  return value;
}

function downloadedFileRows(value: unknown): unknown {
  if (!Array.isArray(value)) {
    return value;
  }
  return value.map((file) =>
    isRecord(file)
      ? Object.fromEntries(
          Object.entries(file).filter(
            ([key]) => !DOWNLOADED_FILE_PLUMBING.has(key),
          ),
        )
      : file,
  );
}

function pick(value: Record<string, unknown>, keys: string[]) {
  return Object.fromEntries(
    keys.filter((key) => key in value).map((key) => [key, value[key]]),
  );
}

export type LoopEntry = {
  loop_value?: unknown;
  output_parameter?: { key?: string } | null;
  output_value?: unknown;
};

export function isLoopShape(value: unknown): value is LoopEntry[][] {
  return (
    Array.isArray(value) &&
    value.length > 0 &&
    value.every(
      (iteration) =>
        Array.isArray(iteration) &&
        iteration.every((entry) => isRecord(entry) && "output_value" in entry),
    )
  );
}

export function isNestedRun(
  value: unknown,
): value is { workflow_run_id: string; outputs: unknown } {
  return isRecord(value) && "workflow_run_id" in value && "outputs" in value;
}

export function detectBlockType(value: unknown): string | undefined {
  if (isLoopShape(value)) return "for_loop";
  if (!isRecord(value)) return undefined;
  if ("status_code" in value && "response_body" in value) return "http_request";
  if ("branch_taken" in value) return "conditional";
  if (isNestedRun(value)) return "workflow_trigger";
  if ("task_id" in value && "status" in value) return "task";
  return undefined;
}

export function outputBlockLabel(key: string): string {
  return key.endsWith("_output") ? key.slice(0, -"_output".length) : key;
}

function shortValue(value: unknown): string | undefined {
  if (isEmptyRunValue(value)) return undefined;
  const text = typeof value === "string" ? value : JSON.stringify(value);
  return text.length > 40 ? `${text.slice(0, 39)}…` : text;
}

function rowsOf(value: unknown): Array<[string, unknown]> {
  const pruned = dropEmpties(value);
  if (isRecord(pruned)) return Object.entries(pruned);
  return isEmptyRunValue(pruned) ? [] : [["value", pruned]];
}

/** Groups for an outputs bag keyed `<block label>_output`, each pruned by its block's rules. */
export function pruneOutputsBag(
  outputs: Record<string, unknown>,
  blockTypes?: BlockTypeLookup,
): PrunedOutput["groups"] {
  return Object.entries(outputs)
    .filter(([key]) => key !== "extracted_information")
    .map(([key, value]) => {
      const label = outputBlockLabel(key);
      return {
        title: label,
        output: pruneBlockOutput(blockTypes?.get(label), value, blockTypes),
      };
    })
    .filter(({ output }) => output.rows.length + output.groups.length > 0);
}

export function pruneBlockOutput(
  blockType: string | undefined,
  value: unknown,
  blockTypes?: BlockTypeLookup,
): PrunedOutput {
  const type = blockType ?? detectBlockType(value);
  if ((type === "for_loop" || type === "while_loop") && isLoopShape(value)) {
    const groups = value
      .map((iteration, index) => ({
        title: `Iteration ${index + 1}`,
        detail: shortValue(iteration[0]?.loop_value),
        output: {
          rows: [],
          groups: iteration
            .map((entry) => {
              const label = outputBlockLabel(entry.output_parameter?.key ?? "");
              return {
                title: label || "output",
                output: pruneBlockOutput(
                  blockTypes?.get(label),
                  entry.output_value,
                  blockTypes,
                ),
              };
            })
            .filter(
              ({ output }) => output.rows.length + output.groups.length > 0,
            ),
        },
      }))
      .filter(({ output }) => output.groups.length > 0);
    return { rows: [], groups };
  }
  if (type === "workflow_trigger" && isNestedRun(value)) {
    // The parent's labels say nothing about a child run's blocks, which are
    // typed by shape instead.
    return {
      rows: [],
      groups: isRecord(value.outputs) ? pruneOutputsBag(value.outputs) : [],
    };
  }
  if (!isRecord(value)) {
    return { rows: rowsOf(value), groups: [] };
  }
  if (type === "http_request") {
    return { rows: rowsOf(pick(value, HTTP_KEYS)), groups: [] };
  }
  if (type && TASK_SHAPED.has(type)) {
    const picked = pick(value, TASK_KEYS);
    if ("downloaded_files" in picked) {
      picked.downloaded_files = downloadedFileRows(picked.downloaded_files);
    }
    return { rows: rowsOf(picked), groups: [] };
  }
  if (type === "conditional") {
    return { rows: rowsOf(pick(value, ["branch_taken"])), groups: [] };
  }
  if (type === "google_sheets_write") {
    return {
      rows: rowsOf(pick(value, ["rows_written", "updated_range"])),
      groups: [],
    };
  }
  if (type === "google_sheets_read") {
    const rows = Array.isArray(value.rows)
      ? value.rows
      : Array.isArray(value.values)
        ? value.values
        : null;
    return {
      rows: rows ? [["row_count", keptItems(rows).total]] : [],
      groups: [],
    };
  }
  return { rows: rowsOf(value), groups: [] };
}
