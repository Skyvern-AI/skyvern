import { artifactIdFromContentUrl } from "@/api/artifactUrls";
import type { Status } from "@/api/types";
import { isTemplateExpression } from "@/util/googleSheetsUrl";
import { isRecord } from "@/util/utils";

import { humanizeKey } from "../../editor/panels/workflowReviewDiff";
import type {
  WorkflowRunBlock,
  WorkflowRunTimelineItem,
} from "../../types/workflowRunTypes";
import type {
  WorkflowBlock,
  WorkflowParameterSensitivity,
} from "../../types/workflowTypes";
import {
  isTruncationMarker,
  keptFields,
  keptItems,
} from "../../workflowRun/responseValueCaps";
import { isEmptyRunValue } from "../runProjections";
import type { RunNetwork } from "./failureTips";

export type SheetResult = {
  rowCount: number;
  columnCount: number;
  // A row is put together when it is drawn: records with different fields make far more cells than values.
  rowAt: (index: number) => Array<unknown>;
  // The names of a table that is no spreadsheet; null puts letters above the columns.
  columns: Array<string> | null;
  // Null when nobody knows where the rows stand in the sheet.
  firstRow: number | null;
  firstColumn: number;
  hasHeader: boolean;
  added: boolean;
  // Rows before the server's cut, without the header.
  total: number;
};

export type ResultFile = {
  name: string;
  size: number | null;
  note: string | null;
  href: string | null;
};

export type ResultEmail = {
  subject: string | null;
  to: Array<string>;
  cc: Array<string>;
  bcc: Array<string>;
  // Undefined while it loads, null when it was not saved.
  body: string | null | undefined;
  html: boolean;
  attachments: Array<string>;
};

export type ResultRow = {
  lead?: string | null;
  title: string;
  text?: string | null;
  side?: string | null;
  href?: string | null;
  status?: Status | null;
  chosen?: boolean;
  // The loop iteration that a click on this row opens.
  iteration?: number;
};

export type ResultPart = { label?: string } & (
  | {
      kind: "values";
      values: Array<[string, unknown]>;
      total: number;
      // Dots stand for a Secret input's value, too, and no click shows it.
      withSecret?: boolean;
    }
  | { kind: "text"; text: string }
  | {
      kind: "code";
      code: string;
      language: "json" | "python";
      firstLine?: number;
    }
  | { kind: "sheet"; sheet: SheetResult }
  | { kind: "files"; files: Array<ResultFile> }
  | { kind: "email"; email: ResultEmail }
  | { kind: "rows"; rows: Array<ResultRow>; total: number }
);

export type PagedFile = {
  name: string | null;
  path: string;
  marks?: Array<string>;
};

/** What a finished block read or made, the same shape for every kind of block. */
export type BlockView = {
  // Keep the original grouping for the large result. The card flattens single fields.
  value?: unknown;
  decidedBy?: string | null;
  // The short word on the block's row in the timeline.
  tag: string | null;
  sentence: string;
  detail: string | null;
  failed: boolean;
  // What the thing is called where it is shown whole, such as a sheet's tab.
  name: string | null;
  given: Array<ResultPart>;
  made: Array<ResultPart>;
  // Dots stand in `made` for values that a click shows.
  dotted: boolean;
  pages: Array<PagedFile>;
  link: { label: string; href: string } | null;
};

export type BlockSource = {
  block: WorkflowRunBlock;
  definition: WorkflowBlock | null;
  children: Array<WorkflowRunTimelineItem>;
  // The block's settings with their placeholders filled in, from its block_inputs artifact.
  // Undefined while it loads, null for a block without one.
  inputs: Record<string, unknown> | null | undefined;
  // The file that a parser read. Not every address tells its name.
  file: { name: string | null; address: string } | null;
  // The names behind an App Action's ids.
  action: { app: string; name: string } | null;
  // The run's own download addresses, which are signed anew on every load.
  runFileUrls: ReadonlyArray<string>;
  parameters: ReadonlyArray<{
    key: string;
    sensitivity?: WorkflowParameterSensitivity;
  }>;
  // The run lost the inbox that its login code goes to, so no advice on the code can help.
  mailboxNeedsReconnect: boolean;
  // How the run went online. Null for a block that is shown without its run.
  network: RunNetwork | null;
  // Dots stand in place of what was written into a PDF, until someone opens it.
  hidesValues: boolean;
};

export type BlockReading = Partial<BlockView>;
export type BlockReader = (source: BlockSource) => BlockReading;

export const TOO_LARGE = "Too large to show";

/** What stands in place of a result when a finished block has nothing to tell. */
export const NOTHING_TOLD = {
  done: "The action completed",
  missing: "No output was saved for this block",
  removed: "The output was removed by data retention",
  tooLarge: "The output is too large to show",
} as const;

/** A block's settings. An App Action keeps the ones of its action among its inputs. */
export function settingsOf({
  block,
  definition,
  inputs,
}: BlockSource): Record<string, unknown> {
  const settings = recordOf(definition);
  return block.block_type === "integration_action"
    ? recordOf(inputs?.inputs ?? settings.inputs)
    : settings;
}

const numbers = new Intl.NumberFormat("en-US");

export function counted(count: number, word: string): string {
  const words = count === 1 ? word : `${word}s`;
  return count === 0 ? `No ${words}` : `${numbers.format(count)} ${words}`;
}

// A currency's code counts only beside decimals: "USD 12.50" is an amount, and "INV 1001" is not.
export const AMOUNT =
  /^[-+(]*(?:(?:[A-Z]{0,3}\p{Sc})?\s?\d[\d.,]*\s?[%\p{Sc}]?|[A-Z]{3}\s?\d[\d.,]*[.,]\d\d|\d[\d.,]*[.,]\d\d\s?[A-Z]{3})\)?$/u;
export const DATE =
  /^(?:\d{1,4}[-/.]\d{1,2}[-/.]\d{1,4}|(?:[a-z]+ \d{1,2},?|\d{1,2} [a-z]+) \d{4})(?:(?:T|,? )\d[\d:.+Z-]*(?: ?[ap]m)?)?$/i;

export function textOf(value: unknown): string | null {
  return typeof value === "string" && value.trim() ? value : null;
}

export function recordOf(value: unknown): Record<string, unknown> {
  return isRecord(value) ? value : {};
}

export function listOf(value: unknown): Array<unknown> {
  return Array.isArray(value) ? keptItems(value).items : [];
}

export function textsOf(value: unknown): Array<string> {
  return listOf(value).flatMap((item) => textOf(item) ?? []);
}

/** A setting's own text, unless it still holds a placeholder. */
export function filledIn(value: unknown): string | null {
  const text = textOf(value);
  return text && !isTemplateExpression(text) ? text : null;
}

export function hostOf(address: unknown): string | null {
  const text = filledIn(address);
  if (!text) return null;
  try {
    return new URL(text).hostname.replace(/^www\./, "") || null;
  } catch {
    return null;
  }
}

/** "2 hours", "1 minute 30 seconds". */
export function inWords(seconds: number): string {
  const parts: Array<[number, string]> = [
    [Math.floor(seconds / 3600), "hour"],
    [Math.floor((seconds % 3600) / 60), "minute"],
    [Math.round(seconds % 60), "second"],
  ];
  return (
    parts
      .filter(([count]) => count > 0)
      .map(([count, word]) => counted(count, word))
      .join(" ") || "0 seconds"
  );
}

const STATUS_TEXT: Record<number, string> = {
  200: "OK",
  201: "Created",
  202: "Accepted",
  204: "No Content",
  301: "Moved Permanently",
  302: "Found",
  304: "Not Modified",
  400: "Bad Request",
  401: "Unauthorized",
  403: "Forbidden",
  404: "Not Found",
  405: "Method Not Allowed",
  408: "Request Timeout",
  409: "Conflict",
  410: "Gone",
  422: "Unprocessable Content",
  429: "Too Many Requests",
  500: "Internal Server Error",
  502: "Bad Gateway",
  503: "Service Unavailable",
  504: "Gateway Timeout",
};

/** "404 Not Found". */
export function httpStatusText(status: number): string {
  const text = STATUS_TEXT[status];
  return text ? `${status} ${text}` : String(status);
}

/** A value as it is, or in words where the server took it out for its size. */
export function shown(value: unknown): unknown {
  return isTruncationMarker(value) ? TOO_LARGE : value;
}

/** A value as JSON, in words where the server took a part out for its size. */
export function jsonOf(value: unknown): string {
  return JSON.stringify(value, (_, part: unknown) => shown(part), 2);
}

export function sheetOf(
  rows: Array<unknown>,
  total: number,
  place: Partial<SheetResult> = {},
): SheetResult {
  const cells = (row: unknown) => (Array.isArray(row) ? row : [row]);
  return {
    rowCount: rows.length,
    columnCount: rows.reduce<number>(
      (widest, row) => Math.max(widest, cells(row).length),
      0,
    ),
    rowAt: (index) => cells(rows[index]).map(shown),
    columns: null,
    firstRow: 1,
    firstColumn: 1,
    hasHeader: false,
    added: false,
    total,
    ...place,
  };
}

/** Records as a table: a column for each field that one of them has. */
export function tableOf(
  records: Array<Record<string, unknown>>,
  total: number,
): SheetResult & { columns: Array<string> } {
  const fieldsOf = (record: Record<string, unknown> | undefined) =>
    record && !isTruncationMarker(record) ? keptFields(record).entries : [];
  const columns = [
    ...new Set(
      records.flatMap((record) => fieldsOf(record).map(([field]) => field)),
    ),
  ];
  return {
    ...sheetOf([], total),
    rowCount: records.length,
    columnCount: Math.max(1, columns.length),
    rowAt: (index) => {
      const record = records[index];
      if (isTruncationMarker(record)) return [TOO_LARGE];
      const fields = new Map(fieldsOf(record));
      return columns.map((column) => shown(fields.get(column)));
    },
    columns,
  };
}

export function wordsIn(text: string): number {
  return text.trim().split(/\s+/).length;
}

/** Any value that a block returned: how much it is in words, and how to show it. Null when it is empty. */
export function contentOf(
  value: unknown,
): { size: string; parts: Array<ResultPart> } | null {
  if (isTruncationMarker(value)) {
    return {
      size: counted(1, "value"),
      parts: [{ kind: "text", text: TOO_LARGE }],
    };
  }
  if (isEmptyRunValue(value)) return null;
  if (typeof value === "string") {
    return {
      size: counted(wordsIn(value), "word"),
      parts: [{ kind: "text", text: value }],
    };
  }
  if (isRecord(value)) {
    const { entries, total } = keptFields(value);
    const only = total === 1 ? entries[0]?.[1] : undefined;
    if (typeof only === "object" && only) return contentOf(only);
    const empty = entries.filter(([, field]) => isEmptyRunValue(field)).length;
    const filled = total - empty;
    return {
      size:
        empty > 0 && filled > 0
          ? `${numbers.format(filled)} of ${counted(total, "value")}`
          : counted(filled, "value"),
      parts: [
        {
          kind: "values",
          values: entries.map(([key, field]) => [key, shown(field)]),
          total,
        },
      ],
    };
  }
  if (!Array.isArray(value)) {
    return {
      size: counted(1, "value"),
      parts: [{ kind: "text", text: String(value) }],
    };
  }

  const { items, total } = keptItems(value);
  if (total === 1 && items.length === 1) return contentOf(items[0]);
  if (items.length === 0) {
    return {
      size: counted(total, "value"),
      parts: [{ kind: "text", text: TOO_LARGE }],
    };
  }
  if (items.every(isRecord)) {
    const table = tableOf(items, total);
    return {
      size: counted(total, "row"),
      parts: [
        {
          kind: "sheet",
          sheet: { ...table, columns: table.columns.map(humanizeKey) },
        },
      ],
    };
  }
  if (items.every((item) => Array.isArray(item) || isTruncationMarker(item))) {
    return {
      size: counted(total, "row"),
      parts: [{ kind: "sheet", sheet: sheetOf(items, total) }],
    };
  }
  const values = items.map(shown);
  return {
    size: counted(total, "value"),
    parts: values.some((item) => typeof item === "object" && item)
      ? [{ kind: "code", code: jsonOf(values), language: "json" }]
      : [
          {
            kind: "rows",
            rows: values.map((item) => ({ title: String(item ?? "—") })),
            total,
          },
        ],
  };
}

// The id at the head of an uploaded file's name in our storage.
const UPLOADED_FILE_ID = /^(file_\d{1,20})(?:_|$)/;

/** Where the server draws the pages of a file in our own storage; null for any other address. */
export function pagesPath(
  address: string,
  workflowRunId: string,
): string | null {
  const artifactId = artifactIdFromContentUrl(address);
  if (artifactId) return `/artifacts/${artifactId}/pages`;
  const lastPart = address.split(/[?#]/)[0]?.split("/").pop() ?? "";
  const fileId = UPLOADED_FILE_ID.exec(lastPart)?.[1];
  return fileId
    ? `/files/${fileId}/pages?workflow_run_id=${encodeURIComponent(workflowRunId)}`
    : null;
}
