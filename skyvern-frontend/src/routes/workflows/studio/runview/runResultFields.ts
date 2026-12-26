import type { WorkflowRunStatusApiResponseWithWorkflow } from "@/api/types";
import { isRecord } from "@/util/utils";

import { buildBlockTypeByLabel } from "../../debugger/recentActivity/runActivity";
import type { WorkflowBlockType } from "../../types/workflowTypes";
import { isTruncationMarker } from "../../workflowRun/responseValueCaps";
import { isMaskedValue } from "../../workflowRun/secretMarkers";
import { isEmptyRunValue } from "../runProjections";
import {
  detectBlockType,
  isNestedRun,
  outputBlockLabel,
  pruneBlockOutput,
} from "./pruneBlockOutput";

type RunResult = Pick<
  WorkflowRunStatusApiResponseWithWorkflow,
  "outputs" | "task_v2" | "workflow"
>;

/** Keys from the run response's root down to one number. */
export type ResultFieldPath = ReadonlyArray<string>;

export type ResultGapReason =
  | "missing"
  | "not-a-number"
  | "redacted"
  | "too-large";

export type ResultFieldReading =
  | { kind: "point"; value: number }
  | { kind: "gap"; reason: ResultGapReason };

type BlockTypes = ReadonlyMap<string, WorkflowBlockType>;
type BlockField = { blockType: string; path: ResultFieldPath };

export function resultFieldKey(path: ResultFieldPath): string {
  return JSON.stringify(path);
}

export function resultFieldLabel(path: ResultFieldPath): string {
  const [section, block, ...rest] = path;
  const title =
    section === "task_v2"
      ? "Task 2.0 output"
      : block === "extracted_information"
        ? "Extracted information"
        : outputBlockLabel(block ?? "");
  return [title, ...rest].join(" › ");
}

export function runBlockTypes(run: RunResult): BlockTypes {
  return buildBlockTypeByLabel(run.workflow?.workflow_definition?.blocks);
}

// A child run's response carries no block types, and the shapes the table
// detects do not include Sheets, whose row and sheet ids are not results.
function childBlockType(value: unknown): string | undefined {
  if (isRecord(value)) {
    if (
      "spreadsheet_id" in value &&
      "sheet_id" in value &&
      "start_row" in value
    ) {
      return "google_sheets_read";
    }
    if ("rows_written" in value && "updated_range" in value) {
      return "google_sheets_write";
    }
  }
  return detectBlockType(value);
}

function blockField(
  outputs: unknown,
  path: ResultFieldPath,
  blockTypes?: BlockTypes,
): BlockField | null {
  const [key, ...rest] = path;
  if (!isRecord(outputs) || key === undefined) return null;
  const value = outputs[key];
  const blockType =
    (blockTypes
      ? (blockTypes.get(outputBlockLabel(key)) ?? detectBlockType(value))
      : childBlockType(value)) ?? "code";
  if (blockType === "workflow_trigger" && isNestedRun(value)) {
    const [section, ...childPath] = rest;
    return section === "outputs" && childPath[0] !== "extracted_information"
      ? blockField(value.outputs, childPath)
      : null;
  }
  return { blockType, path: rest };
}

// Asks the Outputs table's own pruning about one number instead of pruning the whole payload.
function isVisibleNumber(
  run: RunResult,
  path: ResultFieldPath,
  value: number,
  blockTypes: BlockTypes,
): boolean {
  const field =
    path[0] === "task_v2" || path[1] === "extracted_information"
      ? { blockType: "code", path: path.slice(2) }
      : blockField(run.outputs, path.slice(1), blockTypes);
  if (
    !field ||
    (field.blockType === "http_request" && field.path[0] === "status_code")
  ) {
    return false;
  }
  const leaf = field.path.reduceRight<unknown>(
    (inner, key) => ({ [key]: inner }),
    value,
  );
  return pruneBlockOutput(field.blockType, leaf).rows.length > 0;
}

/** The finite numbers in this run's output that the Outputs table shows. Counts the table works out itself, such as a Sheets read's row_count, are not in the output. */
export function numericResultFields(run: RunResult): Array<ResultFieldPath> {
  const blockTypes = runBlockTypes(run);
  const fields: Array<ResultFieldPath> = [];
  const visit = (value: unknown, path: ResultFieldPath) => {
    if (typeof value === "number") {
      if (
        Number.isFinite(value) &&
        isVisibleNumber(run, path, value, blockTypes)
      ) {
        fields.push(path);
      }
      return;
    }
    if (!isRecord(value) || isTruncationMarker(value)) return;
    for (const [key, entry] of Object.entries(value)) {
      visit(entry, [...path, key]);
    }
  };
  visit(run.outputs, ["outputs"]);
  visit(run.task_v2?.output, ["task_v2", "output"]);
  return fields;
}

function emptyReason(value: unknown): ResultGapReason | null {
  if (typeof value === "string" && isMaskedValue(value)) return "redacted";
  if (isTruncationMarker(value)) return "too-large";
  return isEmptyRunValue(value) ? "missing" : null;
}

function valueAtPath(
  run: RunResult,
  path: ResultFieldPath,
): { value: unknown } | { reason: ResultGapReason } {
  let value: unknown = {
    outputs: run.outputs,
    task_v2: { output: run.task_v2?.output },
  };
  for (const key of path) {
    const reason = emptyReason(value);
    if (reason) return { reason };
    if (!isRecord(value)) return { reason: "not-a-number" };
    if (!Object.prototype.hasOwnProperty.call(value, key)) {
      return {
        reason: isTruncationMarker(value._truncated) ? "too-large" : "missing",
      };
    }
    value = value[key];
  }
  const reason = emptyReason(value);
  return reason ? { reason } : { value };
}

export function readResultField(
  run: RunResult,
  path: ResultFieldPath,
): ResultFieldReading {
  const found = valueAtPath(run, path);
  if ("reason" in found) return { kind: "gap", reason: found.reason };
  const { value } = found;
  if (typeof value !== "number" || !Number.isFinite(value)) {
    return { kind: "gap", reason: "not-a-number" };
  }
  return isVisibleNumber(run, path, value, runBlockTypes(run))
    ? { kind: "point", value }
    : { kind: "gap", reason: "missing" };
}
