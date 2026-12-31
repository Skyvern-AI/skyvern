import { Status } from "@/api/types";
import { isRecord } from "@/util/utils";

import { readableName } from "../../readableName";
import {
  isBlockItem,
  type WorkflowRunBlock,
  type WorkflowRunTimelineItem,
} from "../../types/workflowRunTypes";
import { WorkflowBlockTypes } from "../../types/workflowTypes";
import {
  isCappedValue,
  isTruncationMarker,
  keptFields,
  keptItems,
} from "../../workflowRun/responseValueCaps";
import { isMaskedValue, SCRUBBED_VALUE } from "../../workflowRun/secretMarkers";
import { flattenTimelineChronologically } from "../../workflowRun/workflowTimelineUtils";
import { isEmptyRunValue } from "../runProjections";
import {
  isLoopShape,
  type LoopEntry,
  pruneBlockOutput,
  SAVED_FILE_KEYS,
  TASK_SHAPED,
} from "./pruneBlockOutput";

// What a run found out, for the status card on "Overview": the last output that a step gave, as text, pairs and
// tables. If there's nothing to read in it, the card says so or only links to "Outputs", which keeps everything:
// what an earlier step found is not the answer.
export type RunAnswerPart =
  | { kind: "text"; name: string | null; text: string }
  | { kind: "heading"; name: string }
  | { kind: "pair"; name: string; text: string }
  | { kind: "table"; columns: string[]; rows: string[][] };
type Reading = {
  parts: RunAnswerPart[];
  // False when "Outputs" has more: other steps, more columns, or values inside of values.
  complete: boolean;
};
// `step` is the workflow_run_block_id of the step that it comes from.
export type RunAnswer = Reading & { step: string | null };

// Steps that only read: one without an output found nothing. A kind that no list here names, like "Wait", has
// no answer.
const READS: ReadonlySet<string> = new Set([
  WorkflowBlockTypes.EmailInbox,
  WorkflowBlockTypes.Extraction,
  WorkflowBlockTypes.FileURLParser,
  WorkflowBlockTypes.PDFParser,
  WorkflowBlockTypes.PowerBIQuery,
  WorkflowBlockTypes.TextPrompt,
  WorkflowBlockTypes.WebSearch,
]);
// Steps that may also just do something, such as a click: one without an output did.
const MAY_READ: ReadonlySet<string> = new Set([
  WorkflowBlockTypes.Action,
  WorkflowBlockTypes.AgentStep,
  WorkflowBlockTypes.Code,
  WorkflowBlockTypes.ComputerUse,
  WorkflowBlockTypes.FileDownload,
  WorkflowBlockTypes.IntegrationAction,
  WorkflowBlockTypes.Login,
  WorkflowBlockTypes.Navigation,
  WorkflowBlockTypes.Task,
  WorkflowBlockTypes.Validation,
]);
// Steps that only pass a result on: their own output is the answer only when no other step has one.
const PASSES_ON: ReadonlySet<string> = new Set([
  WorkflowBlockTypes.GoogleSheetsRead,
  WorkflowBlockTypes.GoogleSheetsWrite,
  WorkflowBlockTypes.HttpRequest,
]);
// Steps with steps inside. What those found stays in "Outputs".
const HOLDS_STEPS: ReadonlySet<string> = new Set([
  WorkflowBlockTypes.ForLoop,
  WorkflowBlockTypes.Taskv2,
  WorkflowBlockTypes.WhileLoop,
  WorkflowBlockTypes.WorkflowTrigger,
]);
// The answer itself: these names say nothing more.
const UNNAMED = new Set([
  "answer",
  "llm_response",
  "message",
  "output",
  "result",
  "summary",
  "value",
]);
const SHORT_TEXT = 48;
// A table has three columns, and more as long as they are narrow. Counted in letters; a long cell wraps.
const MIN_COLUMNS = 3;
const TABLE_LETTERS = 56;
const CELL_LETTERS = 24;

// A placeholder of the server stays as it is, also as a name.
function nameOf(key: string): string {
  return isMaskedValue(key) ? key : readableName(key);
}

// One line of text, or null for a value that has parts of its own.
function plainText(value: unknown): string | null {
  if (isEmptyRunValue(value)) return "";
  if (typeof value === "boolean") return value ? "Yes" : "No";
  if (typeof value === "string") return value.trim();
  if (typeof value === "number") return String(value);
  if (Array.isArray(value)) {
    const items = value.map(plainText);
    return items.every((item) => item !== null) ? items.join(", ") : null;
  }
  return null;
}

function readTable(value: unknown): Reading | null {
  if (!Array.isArray(value) || !value.every(isRecord)) return null;
  // The letters of each column's widest cell, or null if one of its cells has parts of its own. Reads only
  // the filled cells: in a large result, each row may have other columns.
  const widths = new Map<string, number | null>();
  for (const row of value) {
    for (const [column, cell] of Object.entries(row)) {
      const width = widths.get(column);
      if (width === null) continue;
      const text = plainText(cell);
      widths.set(
        column,
        text === null ? null : Math.max(width ?? column.length, text.length),
      );
    }
  }
  let left = TABLE_LETTERS;
  const columns = [...widths]
    .flatMap(([column, width]) => (width === null ? [] : [{ column, width }]))
    .filter(({ width }, index) => {
      left -= Math.min(CELL_LETTERS, width) + 2;
      return index < MIN_COLUMNS || left >= 0;
    })
    .map(({ column }) => column);
  if (columns.length === 0) return null;
  return {
    parts: [
      {
        kind: "table",
        columns: columns.map(nameOf),
        rows: value.map((row) =>
          columns.map((column) => plainText(row[column]) ?? ""),
        ),
      },
    ],
    complete: columns.length === widths.size,
  };
}

function readField(key: string, value: unknown): Reading {
  const name = nameOf(key);
  const text = plainText(value);
  if (text !== null) {
    const unnamed = UNNAMED.has(key.toLowerCase());
    const long = text.length > SHORT_TEXT || text.includes("\n");
    return {
      parts: [
        unnamed || long
          ? { kind: "text", name: unnamed ? null : name, text }
          : { kind: "pair", name, text },
      ],
      complete: true,
    };
  }
  const table = readTable(value);
  if (table) {
    return { ...table, parts: [{ kind: "heading", name }, ...table.parts] };
  }
  if (!isRecord(value)) return { parts: [], complete: false };
  const lines = Object.entries(value).filter(
    ([, entry]) => plainText(entry) !== null,
  );
  return {
    parts:
      lines.length > 0
        ? [
            { kind: "heading", name },
            ...lines.flatMap(([line, entry]) => readField(line, entry).parts),
          ]
        : [],
    complete: lines.length === Object.keys(value).length,
  };
}

// The server cuts a very large value and leaves a marker in its place.
function withoutMarkers(value: unknown): unknown {
  if (Array.isArray(value)) return keptItems(value).items.map(withoutMarkers);
  if (!isRecord(value)) return value;
  if (isTruncationMarker(value)) return null;
  return Object.fromEntries(
    keptFields(value).entries.map(([key, entry]) => [
      key,
      withoutMarkers(entry),
    ]),
  );
}

// What the step itself returned. An agent step keeps its calls beside it. A step's own row leaves out an empty
// value, such as a query without a hit: the run's outputs still have it.
function resultOf(
  { block_type, label, output }: WorkflowRunBlock,
  outputs: unknown,
): unknown {
  if (output === null || output === undefined) {
    const kept = isRecord(outputs) ? outputs[`${label}_output`] : null;
    return !kept || isEmptyRunValue(kept) ? kept : null;
  }
  // Its rows are only counted, and the marker knows how many there were.
  if (block_type === WorkflowBlockTypes.GoogleSheetsRead) return output;
  return withoutMarkers(
    block_type === WorkflowBlockTypes.AgentStep && isRecord(output)
      ? output.output
      : output,
  );
}

// Code without a "return" gives its variables, so {} is no output. A step on a page has what it read in one field.
function isOutput(blockType: string, result: unknown): boolean {
  const onPage = isRecord(result) && TASK_SHAPED.has(blockType);
  const found = onPage ? result.extracted_information : result;
  if (!isRecord(found)) return found !== null && found !== undefined;
  return Object.keys(found).some((key) => onPage || !SAVED_FILE_KEYS.has(key));
}

// What a started agent or a Task 2.0 step gave: its own steps are not in the timeline.
function givenBy(output: unknown): unknown {
  if (!isRecord(output)) return output;
  if ("workflow_run_id" in output) return output.outputs;
  return "task_id" in output ? output.extracted_information : output;
}

// A loop keeps what each round gave. The run's outputs have only the last round.
function outputsOfRound(entries: LoopEntry[] = []): Record<string, unknown> {
  return Object.fromEntries(
    entries.map(({ output_parameter, output_value }) => [
      output_parameter?.key ?? "",
      output_value,
    ]),
  );
}

// Only the empty lists of a result, each with the word for it.
function emptyLists(value: unknown): unknown {
  if (Array.isArray(value)) return value.length === 0 ? "None" : null;
  if (!isRecord(value)) return null;
  return Object.fromEntries(
    Object.entries(value).map(([key, entry]) => [key, emptyLists(entry)]),
  );
}

type StepOutput = {
  id: string;
  passesOn: boolean;
  // Of an empty output, only the names of its empty lists.
  rows: Array<[string, unknown]>;
  // There's nothing to read in it.
  empty: boolean;
  // It has more than the rows say.
  more: boolean;
};

// The completed steps that gave an output, also an empty one.
function readSteps(
  timeline: WorkflowRunTimelineItem[],
  outputs: unknown,
): StepOutput[] {
  return flattenTimelineChronologically(timeline)
    .filter(isBlockItem)
    .filter(
      ({ block }) =>
        block.status === Status.Completed && block.output !== SCRUBBED_VALUE,
    )
    .flatMap(({ block, children, task_v2_blocks }): StepOutput[] => {
      const { workflow_run_block_id: id, block_type, output } = block;
      const passesOn = PASSES_ON.has(block_type);
      if (HOLDS_STEPS.has(block_type)) {
        const rounds = isLoopShape(output) ? output : [];
        const gave =
          isCappedValue(output) ||
          (children.length > 0
            ? children.some((child) => {
                const round = rounds[child.block?.current_index ?? -1];
                return readSteps([child], outputsOfRound(round)).length > 0;
              })
            : isOutput(block_type, givenBy(output)));
        return gave
          ? [{ id, passesOn, rows: [], empty: false, more: true }]
          : [];
      }
      const reads = READS.has(block_type);
      const result =
        reads || passesOn || MAY_READ.has(block_type)
          ? resultOf(block, outputs)
          : null;
      // The steps of a Task 2.0 step stand in its place, without its own result.
      const more = isCappedValue(output) || Boolean(task_v2_blocks?.length);
      if (!reads && !more && !isOutput(block_type, result)) return [];
      // The files stand above the answer, and why a step on a page failed has a line of its own.
      const rowsOf = (value: unknown) =>
        pruneBlockOutput(block_type, value).rows.filter(
          ([key]) =>
            !SAVED_FILE_KEYS.has(key) &&
            !(key === "failure_reason" && TASK_SHAPED.has(block_type)),
        );
      const filled = rowsOf(result);
      const empty = filled.length === 0 && !more;
      const rows = empty ? rowsOf(emptyLists(result)) : filled;
      // Of a sheet, the answer says only how many rows it has.
      const onlyCounted =
        block_type === WorkflowBlockTypes.GoogleSheetsRead &&
        filled.some(([, count]) => count !== 0);
      return [{ id, passesOn, rows, empty, more: more || onlyCounted }];
    });
}

export function readRunAnswer(
  timeline: WorkflowRunTimelineItem[],
  outputs: unknown,
): RunAnswer {
  const steps = readSteps(timeline, outputs);
  const found = steps.filter((step) => !step.passesOn);
  const [last] = (found.length > 0 ? found : steps).slice(-1);
  if (!last) return { step: null, parts: [], complete: true };
  const fields = last.rows
    .flatMap(([key, value]): Array<[string, unknown]> => {
      if (key !== "extracted_information") return [[key, value]];
      return isRecord(value) ? Object.entries(value) : [["result", value]];
    })
    .map(([key, value]) => readField(key, value));
  const parts = fields.flatMap((field) => field.parts);
  return {
    step: last.empty ? null : last.id,
    parts,
    complete:
      parts.length > 0 &&
      !last.more &&
      fields.every(({ complete }) => complete) &&
      steps.every((step) => step === last || step.empty),
  };
}

// The height of the answer in lines of text: it leaves half of the column to the steps.
const SHOW_ALL_UP_TO = 18;
const CUT_TO = 14;
const TABLE_ROW = 1.45;
const LETTERS_PER_LINE = 50;

function linesOf(part: RunAnswerPart): number {
  if (part.kind === "table") return (part.rows.length + 1) * TABLE_ROW;
  if (part.kind !== "text") return 1;
  return part.text
    .split("\n")
    .reduce(
      (sum, line) =>
        sum + Math.max(1, Math.ceil(line.length / LETTERS_PER_LINE)),
      part.name ? 1 : 0,
    );
}

function cutText(text: string, lines: number): string {
  const start = text
    .split("\n")
    .slice(0, lines)
    .join("\n")
    .slice(0, lines * LETTERS_PER_LINE);
  return start.length === text.length
    ? text
    : `${start.replace(/\s+\S*$/, "")}…`;
}

// The first lines of a long answer, or all of a short one. A part that is there whole is the same object.
export function firstLines(parts: RunAnswerPart[]): RunAnswerPart[] {
  if (parts.reduce((sum, part) => sum + linesOf(part), 0) <= SHOW_ALL_UP_TO) {
    return parts;
  }
  const shown: RunAnswerPart[] = [];
  let left = CUT_TO;
  for (const part of parts) {
    if (left < 2 * TABLE_ROW) break;
    if (part.kind === "table") {
      const rows = part.rows.slice(0, Math.floor(left / TABLE_ROW) - 1);
      shown.push(rows.length < part.rows.length ? { ...part, rows } : part);
    } else if (part.kind === "text") {
      const text = cutText(part.text, Math.floor(left));
      shown.push(text === part.text ? part : { ...part, text });
    } else {
      shown.push(part);
    }
    left -= linesOf(part);
  }
  if (shown[shown.length - 1]?.kind === "heading") shown.pop();
  return shown;
}
