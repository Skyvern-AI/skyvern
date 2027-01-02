import { isRecord } from "@/util/utils";
import { UNFINISHED_OUTCOMES } from "../ember/cards/runGroup";
import type { AccountGroupOutcome } from "../ember/emberTypes";
import { isEmptyRunValue } from "../studio/runProjections";
import {
  isTaskVariantBlock,
  type WorkflowBlockType,
} from "../types/workflowTypes";
import { isCappedValue, isTruncationMarker } from "./responseValueCaps";
import {
  REDACTION_MARKERS,
  SCRUBBED_VALUE,
  SECRET_PARAMETER_TYPES,
} from "./secretMarkers";

// A cell starting with a formula or control character gets a leading quote, so spreadsheets read it as text.
const CSV_FORMULA_PREFIXES = ["=", "+", "-", "@"];
const CSV_CONTROL_PREFIXES = ["\t", "\r", "\n"];
const ENVELOPE_URL_KEYS: ReadonlySet<string> = new Set([
  "downloaded_file_urls",
  "artifact_url",
]);
const ENVELOPE_URL_LIST_FIELDS: ReadonlyArray<[string, string]> = [
  ["downloaded_files", "url"],
  ["documents", "artifact_url"],
];
const LINK_ENVELOPE_BLOCK_TYPES: ReadonlySet<WorkflowBlockType> = new Set([
  "print_page",
  "pdf_fill",
  "split_pdf",
  "data_export",
]);
const LOOP_BLOCK_TYPES: ReadonlySet<WorkflowBlockType> = new Set([
  "for_loop",
  "while_loop",
]);
// Steps that only steer a run. Task steps that do so, such as goto_url, are not listed: they record no data.
const STEERING_BLOCK_TYPES: ReadonlySet<WorkflowBlockType> = new Set([
  "conditional",
  "human_interaction",
  "terminate",
  "wait",
]);

const UNAVAILABLE = "[unavailable]";
const TRUNCATED = "[truncated]";

type OutputState =
  | "recorded"
  | "pending"
  | "unavailable"
  | "redacted"
  | "truncated"
  | "omitted";

type RunBlock = {
  block_type: WorkflowBlockType;
  output_parameter: { key: string };
  loop_blocks?: RunBlock[];
};

type GroupRunRead = {
  status: string;
  created_at: string;
  finished_at: string | null;
  parameters: Record<string, unknown>;
  outputs: Record<string, unknown> | null;
  workflow: {
    modified_at: string;
    workflow_definition: {
      parameters: Array<{
        key: string;
        parameter_type: string;
        workflow_parameter_type?: string;
      }>;
      blocks: RunBlock[];
    };
  };
};

type GroupRowSnapshot = {
  key: string;
  outcome: AccountGroupOutcome;
  run_status: string | null;
};

// What one step of a loop gave. An item whose steps gave nothing has one entry without an output.
type LoopEntry = {
  // The item of each for loop around the step: `loop_value`, then `loop_value_2` for a loop inside it.
  loopValues: Record<string, unknown>;
  output?: unknown;
  isTaskData?: boolean;
};

type FinalOutput = {
  state: OutputState;
  value?: unknown;
  // The entries behind `value` when the last step is a loop that holds a task step.
  loopEntries?: LoopEntry[];
  reason?: "definition_changed";
};

type GroupCsvRow = {
  position: number;
  outcome: string;
  workflowRunId: string | null;
  // null: no inputs were read for the row.
  inputs: Record<string, unknown> | null;
  output: FinalOutput;
};

function csvSafeCell(value: string): string {
  if (
    [...CSV_FORMULA_PREFIXES, ...CSV_CONTROL_PREFIXES].some((prefix) =>
      value.startsWith(prefix),
    ) ||
    CSV_FORMULA_PREFIXES.some((prefix) => value.trimStart().startsWith(prefix))
  ) {
    return `'${value}`;
  }
  return value;
}

function cellText(value: unknown): string {
  if (value === undefined) {
    return UNAVAILABLE;
  }
  if (value === null) {
    return "null";
  }
  if (isTruncationMarker(value)) {
    return TRUNCATED;
  }
  const text = typeof value === "string" ? value : JSON.stringify(value);
  return isCappedValue(value) ? `${TRUNCATED} ${text}` : text;
}

function isScrubbedKey(key: string): boolean {
  return key.startsWith(SCRUBBED_VALUE);
}

// A run's inputs keep the values they ran with, but the definition here is the current one, so after any in-place
// edit it cannot say which keys were credentials when the run ran and none are shown.
function safeInputs(run: GroupRunRead): Record<string, unknown> | null {
  if (Date.parse(run.workflow.modified_at) > Date.parse(run.created_at)) {
    return null;
  }
  const declared = new Set(
    run.workflow.workflow_definition.parameters
      .filter(
        (parameter) =>
          !SECRET_PARAMETER_TYPES.has(parameter.parameter_type) &&
          !(
            parameter.parameter_type === "workflow" &&
            parameter.workflow_parameter_type === "credential_id"
          ),
      )
      .map((parameter) => parameter.key),
  );
  return Object.fromEntries(
    Object.entries(run.parameters).filter(([key]) => declared.has(key)),
  );
}

// The final output is what the last top-level block of the version the run executed recorded under its output key;
// of a task step's record, only the data it read.
function finalOutput(
  row: GroupRowSnapshot,
  run: GroupRunRead | null | undefined,
): FinalOutput {
  if (UNFINISHED_OUTCOMES.has(row.outcome)) {
    return { state: "pending" };
  }
  if (!run || isScrubbedKey(row.key)) {
    return { state: "unavailable" };
  }
  if (run.status !== row.run_status) {
    return { state: "pending" };
  }
  if (
    run.finished_at !== null &&
    Date.parse(run.workflow.modified_at) > Date.parse(run.finished_at)
  ) {
    return { state: "unavailable", reason: "definition_changed" };
  }
  const blocks = run.workflow.workflow_definition.blocks;
  const lastBlock = blocks[blocks.length - 1];
  const key = lastBlock?.output_parameter.key;
  if (key === undefined || !run.outputs || !(key in run.outputs)) {
    return { state: "unavailable" };
  }
  const recorded = run.outputs[key];
  const types = blockTypesByKey([lastBlock!]);
  const entries =
    Array.isArray(recorded) && isTaskLoop(lastBlock!.block_type, types)
      ? loopEntries(recorded, types)
      : undefined;
  const value = entries
    ? shownEntries(entries)
    : shownOutput(recorded, lastBlock!.block_type, types);
  if (value === SCRUBBED_VALUE) {
    return { state: "unavailable" };
  }
  if (typeof value === "string" && REDACTION_MARKERS.has(value)) {
    return { state: "redacted", value };
  }
  if (isCappedValue(recorded)) {
    return { state: "truncated", value };
  }
  return { state: "recorded", value, loopEntries: entries };
}

function blockTypesByKey(
  blocks: RunBlock[],
  types: Map<string, WorkflowBlockType> = new Map(),
): Map<string, WorkflowBlockType> {
  for (const block of blocks) {
    types.set(block.output_parameter.key, block.block_type);
    blockTypesByKey(block.loop_blocks ?? [], types);
  }
  return types;
}

function hasLink(value: unknown): boolean {
  return Array.isArray(value) ? value.some(Boolean) : Boolean(value);
}

// A computer_use step records the same fields as a task step.
function isTaskStep(blockType: WorkflowBlockType): boolean {
  return (
    blockType === "computer_use" ||
    isTaskVariantBlock({ block_type: blockType })
  );
}

function isTaskLoop(
  blockType: WorkflowBlockType,
  types: Map<string, WorkflowBlockType>,
): boolean {
  return (
    LOOP_BLOCK_TYPES.has(blockType) &&
    [...types.values()].some((type) => isTaskStep(type))
  );
}

// A task step's record wraps the data it read in ids, a status and screenshots. A step that read nothing shows the
// answer it wrote (task_v2 puts it into `summary`), else the names of the files it saved, else nothing.
function taskData(recorded: unknown): unknown {
  if (!isRecord(recorded) || recorded.truncated === true) {
    return recorded ?? undefined;
  }
  const given = [recorded.extracted_information, recorded.summary].find(
    (value) => !isEmptyRunValue(value),
  );
  if (given !== undefined) {
    return given;
  }
  // An Extraction that also writes a Parquet file lists it under `export`.
  const names = [recorded, recorded.export]
    .flatMap((part) => (isRecord(part) ? part.downloaded_files : []))
    .flatMap((file) => (isRecord(file) ? (file.filename ?? []) : []));
  return names.length > 0
    ? names.join(", ")
    : (recorded.file_name ?? undefined);
}

function stepType(
  entry: Record<string, unknown>,
  types: Map<string, WorkflowBlockType>,
): WorkflowBlockType | undefined {
  const parameter = entry.output_parameter;
  return isRecord(parameter) && typeof parameter.key === "string"
    ? types.get(parameter.key)
    : undefined;
}

function loopEntries(
  iterations: unknown[],
  types: Map<string, WorkflowBlockType>,
  outerValues: Record<string, unknown> = {},
): LoopEntry[] {
  const depth = Object.keys(outerValues).length + 1;
  const name = depth === 1 ? "loop_value" : `loop_value_${depth}`;
  return iterations.flatMap((iteration) => {
    const steps = [iteration].flat();
    const first = steps[0];
    // Only a for loop records a loop value.
    const item = isRecord(first) ? first.loop_value : undefined;
    const loopValues =
      item === undefined ? outerValues : { ...outerValues, [name]: item };
    const entries = steps.flatMap((step): LoopEntry[] => {
      if (!isRecord(step) || !("output_value" in step)) {
        return [{ loopValues, output: step }];
      }
      const type = stepType(step, types);
      const recorded = step.output_value ?? undefined;
      if (type && LOOP_BLOCK_TYPES.has(type) && Array.isArray(recorded)) {
        return loopEntries(recorded, types, loopValues);
      }
      const output =
        type && STEERING_BLOCK_TYPES.has(type)
          ? undefined
          : shownOutput(recorded, type, types);
      const isTaskData = type !== undefined && isTaskStep(type);
      return output === undefined ? [] : [{ loopValues, output, isTaskData }];
    });
    return entries.length > 0 || item === undefined
      ? entries
      : [{ loopValues }];
  });
}

function shownEntries(entries: LoopEntry[]): unknown {
  return entries.length > 0
    ? entries.map(({ loopValues, output }) => ({
        ...loopValues,
        output_value: output,
      }))
    : undefined;
}

function shownOutput(
  recorded: unknown,
  blockType: WorkflowBlockType | undefined,
  types: Map<string, WorkflowBlockType>,
): unknown {
  if (!blockType) {
    return recorded;
  }
  if (LOOP_BLOCK_TYPES.has(blockType) && Array.isArray(recorded)) {
    return recorded.map((iteration) =>
      Array.isArray(iteration)
        ? iteration.map((entry) =>
            isRecord(entry) && "output_value" in entry
              ? {
                  ...entry,
                  output_value: shownOutput(
                    entry.output_value,
                    stepType(entry, types),
                    types,
                  ),
                }
              : entry,
          )
        : iteration,
    );
  }
  if (isTaskStep(blockType)) {
    return taskData(recorded);
  }
  if (!LINK_ENVELOPE_BLOCK_TYPES.has(blockType) || !isRecord(recorded)) {
    return recorded;
  }
  const kept: Record<string, unknown> = {};
  for (const [key, field] of Object.entries(recorded)) {
    if (!(ENVELOPE_URL_KEYS.has(key) && hasLink(field))) {
      kept[key] = field;
    }
  }
  for (const [listKey, urlKey] of ENVELOPE_URL_LIST_FIELDS) {
    const listed = kept[listKey];
    if (Array.isArray(listed)) {
      kept[listKey] = listed.map((entry) =>
        isRecord(entry) && entry[urlKey]
          ? Object.fromEntries(
              Object.entries(entry).filter(([field]) => field !== urlKey),
            )
          : entry,
      );
    }
  }
  return kept;
}

function isFlatRecord(value: unknown): value is Record<string, unknown> {
  return (
    isRecord(value) &&
    Object.values(value).every(
      (field) => field === null || typeof field !== "object",
    )
  );
}

function elementFields(listName: string, element: unknown) {
  const fields: Record<string, string> = { list_name: listName };
  if (isRecord(element)) {
    for (const [key, value] of Object.entries(element)) {
      fields[`item:${key}`] = cellText(value);
    }
  } else {
    fields.item = cellText(element);
  }
  return fields;
}

function outputLines(output: FinalOutput): Record<string, string>[] {
  if (output.state !== "recorded" || output.value === undefined) {
    return [
      {
        output:
          output.state === "redacted" || output.state === "truncated"
            ? cellText(output.value)
            : (output.reason ?? ""),
      },
    ];
  }
  if (!output.loopEntries) {
    return valueLines(output.value);
  }
  return output.loopEntries.flatMap(
    ({ loopValues, output: given, isTaskData }) => {
      const lines: Record<string, string>[] = isTaskData
        ? valueLines(given)
        : [{ output: given === undefined ? "" : cellText(given) }];
      const values = Object.fromEntries(
        Object.entries(loopValues).map(([name, value]) => [
          `output:${name}`,
          cellText(value),
        ]),
      );
      return lines.map((line) => ({ ...values, ...line }));
    },
  );
}

// A top-level list of flat records becomes one line per record; an object with named lists becomes one line per
// list element, carrying the list name and the object's other fields.
function valueLines(value: unknown): Record<string, string>[] {
  if (
    Array.isArray(value) &&
    value.length > 0 &&
    value.every((element) => isFlatRecord(element))
  ) {
    return value.map((element) => elementFields("", element));
  }
  if (isRecord(value) && Object.values(value).some(Array.isArray)) {
    const base: Record<string, string> = {};
    const lines: Record<string, string>[] = [];
    for (const [field, child] of Object.entries(value)) {
      if (Array.isArray(child) && child.length > 0) {
        for (const element of child) {
          lines.push(elementFields(field, element));
        }
      } else {
        base[`output:${field}`] = cellText(child);
      }
    }
    return lines.length > 0
      ? lines.map((line) => ({ ...base, ...line }))
      : [base];
  }
  return [{ output: cellText(value) }];
}

function columnOrder(column: string): number {
  if (column === "output") return 0;
  if (column.startsWith("output:")) return 1;
  if (column === "list_name") return 2;
  if (column === "item") return 3;
  return 4;
}

function quote(cell: string): string {
  const safe = csvSafeCell(cell);
  return /[",\r\n]/.test(safe) ? `"${safe.split('"').join('""')}"` : safe;
}

// One string per CSV line, so a large export never builds a single string past the engine's length limit.
function buildRunGroupCsv(rows: GroupCsvRow[], origin: string): string[] {
  const inputKeys = [
    ...new Set(rows.flatMap((row) => Object.keys(row.inputs ?? {}))),
  ];
  const expanded = rows.map((row) => outputLines(row.output));
  const outputColumns = [
    ...new Set(expanded.flat().flatMap((line) => Object.keys(line))),
  ];
  outputColumns.sort((a, b) => columnOrder(a) - columnOrder(b));
  const header = [
    "row",
    "outcome",
    "run",
    ...inputKeys.map((key) => `input:${key}`),
    "output_state",
    ...outputColumns,
  ];
  const lines = [header.map(quote).join(",")];
  rows.forEach((row, index) => {
    const base = [
      String(row.position + 1),
      row.outcome,
      row.workflowRunId ? `${origin}/runs/${row.workflowRunId}` : "",
      ...inputKeys.map((key) =>
        row.inputs ? cellText(row.inputs[key]) : UNAVAILABLE,
      ),
      row.output.state,
    ];
    for (const line of expanded[index]!) {
      const cells = [
        ...base,
        ...outputColumns.map((column) => line[column] ?? ""),
      ];
      lines.push(`\r\n${cells.map(quote).join(",")}`);
    }
  });
  return lines;
}

export {
  buildRunGroupCsv,
  cellText,
  csvSafeCell,
  finalOutput,
  isScrubbedKey,
  safeInputs,
};
export type { FinalOutput, GroupCsvRow, GroupRunRead, OutputState };
