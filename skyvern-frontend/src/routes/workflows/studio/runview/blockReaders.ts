import { Status } from "@/api/types";
import { statusIsAFailureType } from "@/routes/tasks/types";
import {
  buildSpreadsheetUrl,
  columnLettersToIndex,
} from "@/util/googleSheetsUrl";
import { safeHttpUrl } from "@/util/httpUrl";
import { compactLocalDateTime } from "@/util/timeFormat";
import { isRecord } from "@/util/utils";

import { getConditionLabel } from "../../editor/nodes/ConditionalNode/branchDisplayUtils";
import {
  hasEvaluations,
  readSendEmailOutput,
  sendEmailOutcomeSummary,
} from "../../types/workflowRunTypes";
import { parseJsonWorkflowParameterValue } from "../../utils";
import {
  filenameForDownloadedFileUrl,
  getBlockDownloadedFileUrls,
} from "../../workflowRun/blockDownloadedFiles";
import {
  isTruncationMarker,
  keptFields,
  keptItems,
} from "../../workflowRun/responseValueCaps";
import { SECRET_ID_PATTERN } from "../../workflowRun/secretMarkers";
import { getConditionalEvaluationError } from "../../workflowRun/workflowTimelineUtils";
import { isEmptyRunValue } from "../runProjections";
import { actionWords, HIDDEN } from "./actionWords";
import { MASK, maskAddress, STORAGE_LABEL } from "./blockCardPrompt";
import { failureOf, requestedHost } from "./blockFailure";
import {
  type BlockReader,
  type BlockSource,
  contentOf,
  counted,
  filledIn,
  hostOf,
  httpStatusText,
  inWords,
  jsonOf,
  listOf,
  NOTHING_TOLD,
  type PagedFile,
  pagesPath,
  recordOf,
  type ResultFile,
  type ResultPart,
  type ResultRow,
  settingsOf,
  sheetOf,
  type SheetResult,
  shown,
  tableOf,
  textOf,
  textsOf,
  TOO_LARGE,
  wordsIn,
} from "./blockResult";
import { closedPdf, holdsDots, withDots } from "./filledPdf";
import { textsIn } from "./pageMarks";
import {
  pruneBlockOutput,
  type PrunedOutput,
  SAVED_FILE_KEYS,
} from "./pruneBlockOutput";
import { handsOverAnswer } from "./stepAnswers";

function partsOf(...parts: Array<ResultPart | null>): Array<ResultPart> {
  return parts.flatMap((part) => part ?? []);
}

function textPart(text: string | null, label?: string): ResultPart | null {
  return text ? { kind: "text", text, label } : null;
}

function valuesPart(
  values: Array<[string, unknown]>,
  total = values.length,
  withSecret?: boolean,
): ResultPart | null {
  return values.length > 0
    ? { kind: "values", values, total, withSecret }
    : null;
}

/** A block's output can hold any address; only one of the web becomes a link. */
function linked<T extends { href?: string | null }>(items: Array<T>): Array<T> {
  return items.map((item) => ({
    ...item,
    href: item.href ? safeHttpUrl(item.href) : null,
  }));
}

function filesPart(files: Array<ResultFile>): ResultPart | null {
  return files.length > 0 ? { kind: "files", files: linked(files) } : null;
}

function rowsPart(
  rows: Array<ResultRow>,
  { total = rows.length, label }: { total?: number; label?: string } = {},
): ResultPart | null {
  return rows.length > 0
    ? { kind: "rows", rows: linked(rows), total, label }
    : null;
}

function bodyPart(body: unknown): ResultPart | null {
  if (isEmptyRunValue(body)) return null;
  const answer = shown(body);
  return typeof answer === "object"
    ? { kind: "code", code: jsonOf(answer), language: "json" }
    : { kind: "text", text: String(answer) };
}

function numberOf(value: unknown): number | null {
  return typeof value === "number" ? value : null;
}

function at(sentence: string, word: string, place: string | null): string {
  return place ? `${sentence} ${word} ${place}` : sentence;
}

/** The answer itself where the server put it alone into an object. */
function onlyField(value: unknown, key: string): unknown {
  return isRecord(value) && Object.keys(value).length === 1 && key in value
    ? value[key]
    : value;
}

function freshUrl(url: string, { runFileUrls }: BlockSource): string {
  return (
    getBlockDownloadedFileUrls(
      { downloaded_file_urls: [url] },
      runFileUrls,
    )[0] ?? url
  );
}

function fileAt(
  source: BlockSource,
  address: unknown,
  name: unknown,
  size: unknown,
): ResultFile | null {
  const url = textOf(address);
  const known = textOf(name);
  if (!url && !known) return null;
  return {
    name: known ?? filenameForDownloadedFileUrl(url ?? ""),
    size: numberOf(size),
    note: null,
    href: url && freshUrl(url, source),
  };
}

function downloadedFiles(
  source: BlockSource,
  output = recordOf(source.block.output),
): Array<ResultFile> {
  // A download from Google Drive lists its files under a name of its own.
  const files = listOf(output.downloaded_files ?? output.files).filter(
    isRecord,
  );
  return files.length > 0
    ? files.flatMap(
        (file) => fileAt(source, file.url, file.filename, file.file_size) ?? [],
      )
    : textsOf(output.downloaded_file_urls).flatMap(
        (url) => fileAt(source, url, null, null) ?? [],
      );
}

function ownFile(
  source: BlockSource,
  output = recordOf(source.block.output),
): ResultFile | null {
  return (
    downloadedFiles(source, output)[0] ??
    fileAt(
      source,
      output.artifact_url,
      output.file_name ?? output.filename,
      output.file_size ?? output.size_bytes,
    )
  );
}

function pagesOf(
  files: Array<ResultFile | null>,
  { block }: BlockSource,
): Array<PagedFile> {
  return files.flatMap((file) => {
    const path =
      file?.href && /\.pdf$/i.test(file.name)
        ? pagesPath(file.href, block.workflow_run_id)
        : null;
    return file && path ? [{ name: file.name, path }] : [];
  });
}

function pagesRead(source: BlockSource): Array<PagedFile> {
  const { block, file } = source;
  if (!file) return [];
  const ending = /\.[a-z0-9]{2,5}$/i.exec(file.name ?? "")?.[0].toLowerCase();
  const isPdf =
    block.block_type === "pdf_parser" ||
    settingsOf(source).file_type === "pdf" ||
    ending === undefined ||
    ending === ".pdf";
  const path = isPdf ? pagesPath(file.address, block.workflow_run_id) : null;
  return path ? [{ name: file.name, path }] : [];
}

function unpackedFiles(
  output: unknown,
  { runFileUrls }: BlockSource,
): Array<ResultFile> | null {
  const members = listOf(output);
  const isArchive =
    members.length > 0 &&
    members.every(
      (member) =>
        isRecord(member) &&
        textOf(member.file_name) !== null &&
        textOf(member.file_path) !== null &&
        "file_size" in member,
    );
  if (!isArchive) return null;
  return members.filter(isRecord).map((member) => ({
    name: String(member.file_name),
    size: numberOf(member.file_size),
    note: null,
    href:
      runFileUrls.find(
        (url) => filenameForDownloadedFileUrl(url) === member.run_file,
      ) ?? null,
  }));
}

/** A table file as its program shows it, with the names in row 1. */
function worksheetOf(
  records: Array<Record<string, unknown>>,
  total: number,
  isExcel: boolean,
): SheetResult {
  const { columns, rowAt, rowCount, ...table } = tableOf(records, total);
  return {
    ...table,
    rowCount: rowCount + 1,
    rowAt: (index) => {
      if (index === 0) return columns;
      const cells = rowAt(index - 1);
      // The Excel reader writes "nan" for an empty cell.
      return isExcel
        ? cells.map((cell) => (cell === "nan" ? "" : cell))
        : cells;
    },
    columns: null,
    hasHeader: true,
  };
}

export const readParsedFile: BlockReader = (source) => {
  const { block, file } = source;
  const name = file?.name ?? "the file";
  const hasSchema = !isEmptyRunValue(settingsOf(source).json_schema);
  const output = hasSchema
    ? block.output
    : onlyField(onlyField(block.output, "output"), "value");
  // A parser that could not read every page still completes, and names the pages here.
  const pageNote = textOf(block.failure_reason);
  const pages = pagesRead(source);
  const shared = { name: file?.name ?? null, detail: pageNote, pages };

  if (!hasSchema && typeof output === "string" && output.trim()) {
    const text = pageNote
      ? output.replace(`[${pageNote}]`, "").trimStart()
      : output;
    const size = counted(text ? wordsIn(text) : 0, "word");
    return {
      ...shared,
      tag: size,
      sentence: `${size} read from ${name}`,
      made: partsOf(textPart(text)),
    };
  }
  if (!hasSchema && Array.isArray(output)) {
    const { items, total } = keptItems(output);
    const files = unpackedFiles(output, source);
    if (files) {
      const size = counted(total, "file");
      return {
        ...shared,
        tag: size,
        sentence: `${size} unpacked from ${name}`,
        made: partsOf(filesPart(files)),
      };
    }
    if (items.length > 0 && items.every(isRecord)) {
      const size = counted(total, "row");
      return {
        ...shared,
        tag: size,
        sentence: `${size} read from ${name}`,
        made: [
          {
            kind: "sheet",
            sheet: worksheetOf(
              items,
              total,
              settingsOf(source).file_type === "excel" ||
                /\.xls[a-z]?$/i.test(name),
            ),
          },
        ],
      };
    }
  }
  const content = contentOf(output);
  return {
    ...shared,
    pages: pages.map((page) => ({ ...page, marks: textsIn(output) })),
    tag: content?.size ?? null,
    sentence: `${content?.size ?? (hasSchema ? "No values" : "No text")} found in ${name}`,
    made: content?.parts ?? [],
  };
};

function pageHost({ block }: BlockSource): string | null {
  return hostOf(block.final_url) ?? hostOf(block.url);
}

export const readExtraction: BlockReader = (source) => {
  const output = recordOf(source.block.output);
  const content = contentOf(output.extracted_information);
  const exported = isRecord(output.export)
    ? ownFile(source, output.export)
    : null;
  return {
    value: output.extracted_information,
    tag: content?.size ?? null,
    sentence: at(
      `${content?.size ?? "No values"} found`,
      "on",
      pageHost(source),
    ),
    made: [
      ...(content?.parts ?? []),
      ...partsOf(
        filesPart([
          ...downloadedFiles(source),
          ...(exported ? [exported] : []),
        ]),
      ),
    ],
  };
};

/** For a step that says nothing itself. The server keeps the newest action first. */
function lastActionSaid({ actions, block_type }: BlockSource["block"]) {
  const newest = actions?.[0];
  if (!newest) return null;
  const words = actionWords(newest, block_type);
  return (
    words.reason ??
    (words.value === HIDDEN
      ? words.verb + (words.code ? " the code " : " ") + HIDDEN
      : null)
  );
}

export const readBrowserBlock: BlockReader = (source) => {
  const { block } = source;
  const output = recordOf(block.output);
  const content = contentOf(output.extracted_information);
  const files = downloadedFiles(source);
  const host = pageHost(source);
  const opened = block.block_type === "goto_url" && host;
  const sentence =
    textOf(block.finish_reason) ??
    textOf(output.summary) ??
    (content && at(`${content.size} found`, "on", host)) ??
    (files.length > 0 ? `${counted(files.length, "file")} downloaded` : null) ??
    (opened ? `Opened ${host}` : null) ??
    lastActionSaid(block);
  return {
    sentence: sentence ?? undefined,
    value: output.extracted_information,
    made: [...(content?.parts ?? []), ...partsOf(filesPart(files))],
  };
};

export const readDownload: BlockReader = (source) => {
  const files = downloadedFiles(source);
  const size = counted(files.length, "file");
  return {
    tag: files.length > 0 ? size : null,
    sentence: source.block.output ? `${size} downloaded` : undefined,
    made: partsOf(filesPart(files)),
    pages: pagesOf(files, source),
  };
};

export const readPrintedPage: BlockReader = (source) => {
  const file = ownFile(source);
  return {
    tag: file && counted(1, "file"),
    sentence: file ? `The page was saved as ${file.name}` : undefined,
    made: partsOf(file && filesPart([file])),
    pages: pagesOf([file], source),
  };
};

export const readExport: BlockReader = (source) => {
  const file = ownFile(source);
  const rows = numberOf(recordOf(source.block.output).row_count);
  return {
    tag: file && counted(1, "file"),
    sentence: file
      ? `${rows === null ? "The data was" : counted(rows, "row")} saved as ${file.name}`
      : undefined,
    made: partsOf(file && filesPart([file])),
  };
};

export const readFilledPdf: BlockReader = (source) => {
  const { block, hidesValues, parameters } = source;
  const filled = recordOf(block.output);
  const output = hidesValues ? closedPdf(filled) : filled;
  const { entries, total } = keptFields(recordOf(output.fields));
  const skipped = listOf(output.skipped_fields).filter(isRecord);
  const file = ownFile(source);
  const name = file?.name ?? source.file?.name ?? "the PDF";
  // The PDF has a Secret input's value and the output its placeholder, so the dots stay once the PDF is open.
  const withSecret = parameters.some(
    ({ sensitivity }) => sensitivity === "secret",
  );
  const covered = (value: unknown) =>
    withSecret && SECRET_ID_PATTERN.test(String(value)) ? MASK : value;
  const made = partsOf(
    file && filesPart([file]),
    valuesPart(
      entries.map(([key, value]) => [key, covered(value)]),
      total,
      withSecret,
    ),
    rowsPart(
      skipped.map((field) => ({
        title:
          textOf(field.field_name) ??
          textOf(covered(field.value)) ??
          (typeof field.anchor_id === "number"
            ? `Anchor ${field.anchor_id}`
            : "A field without a name"),
        text: textOf(field.reason),
      })),
      { label: "Not filled in" },
    ),
  );
  return {
    tag: file && counted(1, "file"),
    sentence: `${counted(total, "field")} filled in ${name}`,
    detail:
      skipped.length > 0
        ? `${counted(skipped.length, "value")} ${skipped.length === 1 ? "was" : "were"} not filled in`
        : null,
    made,
    dotted: hidesValues && holdsDots(made),
    pages: pagesOf([file], source),
  };
};

function pageRange(range: unknown): string | null {
  const [first, last] = Array.isArray(range) ? range : [];
  if (typeof first !== "number" || typeof last !== "number") return null;
  return first === last ? `Page ${first}` : `Pages ${first} to ${last}`;
}

export const readSplitPdf: BlockReader = (source) => {
  const output = recordOf(source.block.output);
  const files = listOf(output.documents)
    .filter(isRecord)
    .flatMap((document) => {
      const file = fileAt(
        source,
        document.artifact_url,
        document.file_name ?? document.name,
        document.file_size,
      );
      return file ? [{ ...file, note: pageRange(document.page_range) }] : [];
    });
  const skipped = listOf(output.skipped).filter(isRecord);
  const pages = numberOf(output.source_page_count);
  return {
    tag: files.length > 0 ? counted(files.length, "file") : null,
    sentence: at(
      `${counted(files.length, "file")} made`,
      "from",
      pages === null ? (source.file?.name ?? null) : counted(pages, "page"),
    ),
    detail:
      skipped.length > 0
        ? `${counted(skipped.length, "part")} ${skipped.length === 1 ? "was" : "were"} left out`
        : null,
    made: partsOf(
      filesPart(files),
      rowsPart(
        skipped.map((part) => ({
          title: textOf(part.value) ?? `Part ${Number(part.index) + 1}`,
          text: textOf(part.reason),
        })),
        { label: "Left out" },
      ),
    ),
    pages: pagesOf(files, source),
  };
};

export const readUpload: BlockReader = (source) => {
  const { block } = source;
  const output = onlyField(block.output, "value");
  const addresses = Array.isArray(output) ? textsOf(output) : textsOf([output]);
  const { storage_type: storage } = settingsOf(source);
  const place =
    block.block_type === "file_upload" ||
    block.block_type === "integration_action"
      ? (STORAGE_LABEL[storage as keyof typeof STORAGE_LABEL] ?? null)
      : "S3";
  const size = counted(addresses.length, "file");
  // A file in Google Drive has an address without its name.
  const inDrive = place === STORAGE_LABEL.google_drive;
  return {
    tag: addresses.length > 0 ? size : null,
    sentence:
      addresses.length > 0
        ? at(`${size} saved`, "to", place)
        : "No file to save",
    made: partsOf(
      inDrive
        ? rowsPart(
            addresses.map((address) => ({ title: address, href: address })),
          )
        : filesPart(
            addresses.map((address) => ({
              name:
                maskAddress(address).split(/[?#]/)[0]?.split("/").pop() ||
                maskAddress(address),
              size: null,
              note: maskAddress(address),
              href: address,
            })),
          ),
    ),
  };
};

type SheetPlace = {
  tab: string | null;
  cells: string | null;
  column: number | null;
  row: number | null;
};

/** The parts of "'North region'!B7:D9". */
function placeOf(range: unknown): SheetPlace {
  const found = /^(?:'((?:[^']|'')+)'|([^!]+))!((?:([A-Z]+)(\d+)?)?.*)/.exec(
    textOf(range) ?? "",
  );
  return {
    tab: found?.[1]?.replace(/''/g, "'") ?? found?.[2] ?? null,
    cells: found?.[3] || null,
    column: found?.[4] ? columnLettersToIndex(found[4]) : null,
    row: found?.[5] ? Number(found[5]) : null,
  };
}

function sheetLink(output: Record<string, unknown>) {
  const id = textOf(output.spreadsheet_id);
  const tab = numberOf(output.sheet_id);
  return id
    ? {
        label: "Open in Google Sheets",
        href: `${buildSpreadsheetUrl(id)}${tab === null ? "" : `#gid=${tab}`}`,
      }
    : null;
}

export const readSheet: BlockReader = (source) => {
  const output = recordOf(source.block.output);
  const { items, total } = keptItems(
    Array.isArray(output.values) ? output.values : [],
  );
  const rows = Array.isArray(output.rows)
    ? keptItems(output.rows).total
    : total;
  const place = placeOf(output.range);
  const tab = textOf(output.sheet_title) ?? place.tab;
  const size = counted(rows, "row");
  return {
    tag: size,
    sentence:
      rows > 0
        ? at(`${size} read`, "from", tab)
        : at(size, "in", [tab, place.cells].filter(Boolean).join(", ") || null),
    name: tab,
    link: sheetLink(output),
    made:
      items.length > 0
        ? [
            {
              kind: "sheet",
              sheet: sheetOf(items, rows, {
                firstRow: (numberOf(output.start_row) ?? 0) + 1,
                firstColumn: (numberOf(output.start_column) ?? 0) + 1,
                hasHeader: Array.isArray(output.rows),
              }),
            },
          ]
        : [],
  };
};

/** The rows as the builder typed them, when no placeholder stands in them. */
function typedRows(values: unknown): Array<Array<unknown>> | null {
  const rows = parseJsonWorkflowParameterValue(filledIn(values));
  return Array.isArray(rows) && rows.every(Array.isArray) ? rows : null;
}

export const readSheetWrite: BlockReader = (source) => {
  const { block, inputs } = source;
  const output = recordOf(block.output);
  const written = numberOf(output.rows_written);
  if (written === null) return {};

  const range = output.updated_range ?? output.requested_destination;
  const { tab, column, row } = placeOf(range);
  const added = output.write_mode === "append";
  // Google does not always say where it put added rows.
  const firstRow = added && !textOf(output.updated_range) ? null : (row ?? 1);
  const size = counted(written, "row");
  const sentence = at(`${size} ${added ? "added" : "written"}`, "to", tab);
  const sent =
    (Array.isArray(inputs?.rows)
      ? keptItems(inputs.rows).items.filter(Array.isArray)
      : typedRows(settingsOf(source).values)) ?? [];
  const wentWrong = block.status !== Status.Completed;
  return {
    tag: size,
    // The write happened even where the block then failed on its destination.
    sentence: wentWrong ? undefined : sentence,
    detail: wentWrong ? sentence : null,
    name: tab,
    link: sheetLink(output),
    made: partsOf(
      sent.length > 0
        ? {
            kind: "sheet",
            sheet: sheetOf(sent, written, {
              firstRow,
              firstColumn: column ?? 1,
              added,
            }),
          }
        : textOf(range) && inputs !== undefined
          ? valuesPart([["range", range]])
          : null,
    ),
  };
};

export const readPowerBi: BlockReader = ({ block }) => {
  const rows = Array.isArray(block.output) ? block.output : [];
  const { items, total } = keptItems(rows);
  const size = counted(total, "row");
  return {
    tag: size,
    sentence: `${size} read from Power BI`,
    made: items.every(isRecord)
      ? items.length > 0
        ? [{ kind: "sheet", sheet: tableOf(items, total) }]
        : []
      : (contentOf(block.output)?.parts ?? []),
  };
};

const EMAIL_TAG = {
  accepted: "Sent",
  failed: "Not sent",
  unknown: "Unknown",
} as const;

export const readSentEmail: BlockReader = (source) => {
  const { block, inputs, parameters } = source;
  const sent = readSendEmailOutput(block.output);
  if (!sent) {
    // The output of an older send says only that it worked.
    return block.status === Status.Completed
      ? { tag: EMAIL_TAG.accepted, sentence: EMAIL_TAG.accepted }
      : {};
  }
  const tag = EMAIL_TAG[sent.outcome];
  if (sent.subject === null) {
    // A refused send, and one that an earlier try had done, return no part of the message.
    return { tag, sentence: sendEmailOutcomeSummary(sent) };
  }
  const typed = filledIn(block.body);
  // The server sends the parameter's value when the text is only its key.
  const isKey = parameters.some(({ key }) => key === typed);
  const format = inputs?.body_format ?? settingsOf(source).body_format;
  const people = [...sent.to, ...sent.cc, ...sent.bcc];
  return {
    tag,
    sentence:
      sent.outcome === "accepted"
        ? at(
            "Sent",
            "to",
            people.length > 1 ? `${people.length} people` : (people[0] ?? null),
          )
        : sendEmailOutcomeSummary(sent),
    made: [
      {
        kind: "email",
        email: {
          subject: textOf(sent.subject),
          to: sent.to,
          cc: sent.cc,
          bcc: sent.bcc,
          body:
            textOf(inputs?.body) ??
            (isKey ? null : typed) ??
            (inputs === undefined ? undefined : null),
          html: format === "html",
          attachments: sent.attachments.map(
            (attachment) => attachment.split("/").pop() || attachment,
          ),
        },
      },
    ],
  };
};

function inboxRow(email: Record<string, unknown>): ResultRow {
  if ("matched" in email && !("subject" in email)) {
    return {
      title:
        textOf(email.reason) ?? textOf(email.rule) ?? "No reason was given",
      side:
        email.matched === true
          ? "Matched"
          : email.matched === false
            ? "Left alone"
            : "Undecided",
    };
  }
  const date = textOf(email.date);
  return {
    lead: textOf(email.from_name) ?? textOf(email.from_email),
    title: textOf(email.subject) ?? "No subject",
    text:
      textOf(email.snippet) ??
      textOf(email.body_text)?.trim().split("\n")[0] ??
      null,
    side: date && compactLocalDateTime(date),
  };
}

export const readInbox: BlockReader = (source) => {
  const output = recordOf(source.block.output);
  const settings = settingsOf(source);
  const { items, total } = keptItems(
    Array.isArray(output.emails) ? output.emails : [],
  );
  const action = textOf(output.organize_action);
  const label = filledIn(settings.organize_label);
  const found = numberOf(output.matched_count) ?? total;
  const organized = counted(numberOf(output.organized_count) ?? 0, "email");
  const done: Record<string, string> = {
    label: label ? `labeled ${label}` : "labeled",
    move: label ? `moved to ${label}` : "moved",
    archive: "archived",
    mark_read: "marked as read",
  };
  const skipped = listOf(output.skipped_messages).length;
  const size = counted(found, "email");
  return {
    tag: found > 0 ? size : null,
    sentence:
      found === 0
        ? "No emails matched"
        : action && done[action]
          ? `${organized} ${done[action]}`
          : `${size} found`,
    detail:
      skipped > 0
        ? `${counted(skipped, "email")} ${skipped === 1 ? "was" : "were"} too large to read`
        : null,
    made: partsOf(
      rowsPart(items.filter(isRecord).map(inboxRow), { total }),
      filesPart(downloadedFiles(source)),
    ),
  };
};

function savedByCode(source: BlockSource): {
  files: Array<ResultFile>;
  returned: unknown;
} {
  const output = recordOf(source.block.output);
  const { downloaded_files, downloaded_file_urls } = output;
  const files = downloadedFiles(source, {
    downloaded_files,
    downloaded_file_urls,
  });
  if (files.length === 0) return { files, returned: source.block.output };
  const returned = Object.fromEntries(
    Object.entries(output).filter(([key]) => !SAVED_FILE_KEYS.has(key)),
  );
  return { files, returned: onlyField(returned, "value") };
}

export const readCode: BlockReader = (source) => {
  const { block } = source;
  const { prompt } = settingsOf(source);
  const { files, returned } = savedByCode(source);
  if (block.status !== Status.Completed) {
    return { made: partsOf(filesPart(files)) };
  }
  const given = partsOf(textPart(filledIn(prompt)));
  const content = contentOf(returned);
  const saved = files.length > 0 ? counted(files.length, "file") : null;
  return {
    value: returned,
    tag: content?.size ?? saved,
    sentence:
      saved && !content
        ? `${saved} saved`
        : `${content?.size ?? "No values"} returned`,
    given,
    made: [...(content?.parts ?? []), ...partsOf(filesPart(files))],
  };
};

export const readHttp: BlockReader = (source) => {
  const { block, runFileUrls } = source;
  const output = recordOf(block.output);
  const settings = settingsOf(source);
  const host = requestedHost(source);
  const address = textOf(output.request_url) ?? filledIn(settings.url);
  const method = textOf(output.request_method) ?? textOf(settings.method);
  const asked: Array<[string, unknown]> = [
    ["method", method],
    ["address", address && maskAddress(address, { pathTokens: true })],
    ["body", output.request_body],
  ];
  const given = partsOf(
    valuesPart(asked.filter(([, value]) => !isEmptyRunValue(value))),
  );
  const fileName = textOf(output.file_name);
  if (fileName) {
    return {
      tag: counted(1, "file"),
      sentence: `The answer from ${host} was saved as ${fileName}`,
      given,
      made: partsOf(
        filesPart([
          {
            name: fileName,
            size: numberOf(output.file_size),
            note: null,
            href:
              runFileUrls.find(
                (url) =>
                  filenameForDownloadedFileUrl(url) ===
                  (output.run_file ?? fileName),
              ) ?? null,
          },
        ]),
      ),
    };
  }
  const status = numberOf(output.status_code);
  const failed =
    block.status !== null && statusIsAFailureType({ status: block.status });
  const reason =
    block.status === Status.Completed ? null : textOf(block.failure_reason);
  // The server writes "HTTP 503 (after 3 tries): the answer" or "Request timed out after 30 seconds (after 3 tries)",
  // and the pane has its own words for what stands before the tries.
  const [, tries = "", answer] =
    /^\s*(?:HTTP\s+\d{3}\b|Request timed out after \d+ seconds)(\s\(after \d+ tries\))?:?\s*([\s\S]*)$/i.exec(
      reason ?? "",
    ) ?? [];
  if (status === null || status === 0) {
    if (!failed) return { given };
    const { sentence, detail } = failureOf(source);
    return {
      given,
      sentence: `${sentence}${tries}`,
      detail: textOf(
        answer ?? (detail?.trim() === sentence.trim() ? null : detail),
      ),
    };
  }
  const body = recordOf(output.response_body);
  const error = recordOf(body.error);
  const detail = failed
    ? (textOf(body.message) ??
      textOf(body.error_description) ??
      textOf(body.error) ??
      textOf(error.message) ??
      textOf(body.detail) ??
      textOf(body.title))
    : null;
  const messageOnly =
    detail !== null &&
    Object.keys(body).length === 1 &&
    (!isRecord(body.error) || Object.keys(error).length === 1);
  // An old run saved its body under another name, and the server cuts a large one out.
  const bodyStands =
    output.response_body !== undefined &&
    !isTruncationMarker(output.response_body);
  return {
    tag: String(status),
    sentence: `${httpStatusText(status)} from ${host}${tries}`,
    detail:
      detail ??
      (answer === undefined ? reason : bodyStands ? null : textOf(answer)),
    given,
    made: messageOnly ? [] : partsOf(bodyPart(output.response_body)),
  };
};

export const readTextPrompt: BlockReader = ({ block, inputs }) => {
  const answer = onlyField(onlyField(block.output, "llm_response"), "value");
  const content = contentOf(answer);
  return {
    tag: content?.size ?? null,
    sentence: `${content?.size ?? "No text"} ${typeof answer === "string" ? "written" : "returned"}`,
    given: partsOf(textPart(textOf(inputs?.prompt) ?? filledIn(block.prompt))),
    made: content?.parts ?? [],
  };
};

export const readAgent: BlockReader = ({ block, inputs }) => {
  const output = recordOf(block.output);
  const calls = block.tool_calls ?? output.tool_calls;
  const steps = Array.isArray(calls)
    ? calls.filter((call) => !handsOverAnswer(call)).length
    : (numberOf(calls) ?? 0);
  const content = contentOf(output.output);
  const completed = block.status === Status.Completed;
  return {
    value: output.output,
    tag: steps > 0 ? counted(steps, "step") : null,
    sentence: completed
      ? `${content ? "Answer" : "No answer"}${steps > 0 ? ` after ${counted(steps, "step")}` : ""}`
      : undefined,
    given: partsOf(textPart(textOf(inputs?.prompt) ?? filledIn(block.prompt))),
    made: content?.parts ?? [],
  };
};

function joined(...texts: Array<unknown>): string | null {
  return (
    texts
      .filter((text) => typeof text === "number" || textOf(text))
      .join(" · ") || null
  );
}

export const readSearch: BlockReader = ({ block }) => {
  const output = recordOf(block.output);
  const rowsFrom = (
    key: string,
    row: (item: Record<string, unknown>) => ResultRow,
  ) => listOf(output[key]).filter(isRecord).map(row);
  const rows: Array<ResultRow> = [
    ...rowsFrom("local_results", (place) => ({
      title: textOf(place.title) ?? "No title",
      text: joined(place.address, place.phone),
      side: typeof place.rating === "number" ? `Rating ${place.rating}` : null,
      href: textOf(place.website),
    })),
    ...rowsFrom("shopping_results", (offer) => ({
      title: textOf(offer.title) ?? "No title",
      text: textOf(offer.source),
      side: joined(offer.price),
      href: textOf(offer.link),
    })),
    ...rowsFrom("results", (page) => ({
      title: textOf(page.title) ?? "No title",
      text: textOf(page.snippet),
      side: textOf(page.display_link) ?? hostOf(page.link),
      href: textOf(page.link),
    })),
  ];
  const size = counted(rows.length, "result");
  const query = textOf(output.query);
  const card = Object.entries(recordOf(output.knowledge_graph)).filter(
    ([, value]) => !isEmptyRunValue(value),
  );
  return {
    tag: rows.length > 0 ? size : null,
    sentence: at(size, "for", query && `“${query}”`),
    made: [
      ...(contentOf(output.prompt_output)?.parts ?? []),
      ...partsOf(valuesPart(card), rowsPart(rows)),
    ],
  };
};

export const readDecision: BlockReader = ({ block }) => {
  const words = (text: unknown) =>
    isTruncationMarker(text) ? TOO_LARGE : textOf(text);
  const branches = hasEvaluations(block.output)
    ? listOf(block.output.evaluations)
        .filter((branch) => !isTruncationMarker(branch))
        .filter(isRecord)
        .map((branch, index) => ({
          label: getConditionLabel(
            { is_default: branch.is_default === true },
            numberOf(branch.branch_index) ?? index,
          ),
          isDefault: branch.is_default === true,
          taken: branch.is_matched === true,
          next: textOf(branch.next_block_label),
          condition: words(branch.original_expression),
          filled: words(branch.rendered_expression),
          error: words(branch.error),
          result: branch.result,
        }))
    : [];
  const taken = branches.find((branch) => branch.taken);
  const next = taken?.next ?? block.executed_branch_next_block;
  return {
    tag: taken?.label ?? null,
    sentence:
      block.status === Status.Completed
        ? next
          ? `Went on with ${next}`
          : "No block follows this branch"
        : undefined,
    detail:
      block.status === Status.Completed
        ? (getConditionalEvaluationError(block)?.summary ?? null)
        : undefined,
    made: partsOf(
      rowsPart(
        branches.map(
          ({ condition, error, filled, isDefault, label, result, taken }) => ({
            lead: label,
            title: isDefault
              ? "When no condition is true"
              : (condition ?? "No condition"),
            text: error ?? (filled !== condition ? filled : null),
            side: error
              ? "Evaluation error"
              : isDefault || typeof result !== "boolean"
                ? null
                : result
                  ? "True"
                  : "False",
            chosen: taken,
          }),
        ),
      ),
    ),
  };
};

export const readValidation: BlockReader = ({ block }) => {
  const passed = block.status === Status.Completed;
  return {
    tag: passed
      ? "Passed"
      : block.status === Status.Terminated
        ? "Didn't pass"
        : null,
    // The server keeps the newest action first.
    sentence: passed
      ? (textOf(block.finish_reason) ??
        textOf(block.actions?.[0]?.reasoning) ??
        "Passed")
      : undefined,
    given: partsOf(
      valuesPart(
        (
          [
            ["complete_if", filledIn(block.complete_criterion)],
            ["terminate_if", filledIn(block.terminate_criterion)],
          ] as Array<[string, string | null]>
        ).filter(([, criterion]) => criterion !== null),
      ),
    ),
  };
};

export const readApproval: BlockReader = ({ block, inputs }) => {
  const who = textOf(inputs?.decided_by);
  const approved = block.status === Status.Completed;
  const canceled = block.status === Status.Canceled;
  const yes = textOf(block.positive_descriptor) ?? "Approve";
  const no = textOf(block.negative_descriptor) ?? "Reject";
  return {
    decidedBy: who,
    tag: approved ? yes : null,
    sentence: approved
      ? who
        ? `${who} chose “${yes}”`
        : `The answer was “${yes}”`
      : canceled
        ? // "Reject" cancels the run, so the two cannot be told apart afterwards.
          `${who ? `${who} canceled the run` : "The run was canceled"} while it waited for an answer`
        : undefined,
    given: partsOf(textPart(textOf(block.instructions))),
    made: partsOf(
      rowsPart([
        { title: yes, chosen: approved },
        { title: no, chosen: false },
      ]),
    ),
  };
};

export const readWait: BlockReader = (source) => {
  const seconds =
    numberOf(source.block.wait_sec) ?? numberOf(settingsOf(source).wait_sec);
  return {
    sentence: seconds === null ? undefined : `Waited ${inWords(seconds)}`,
  };
};

export const readTerminate: BlockReader = ({ block }) => ({
  sentence:
    textOf(block.failure_reason) ??
    textOf(recordOf(block.output).reason) ??
    "The run was ended here",
  detail: null,
  failed: false,
});

/** What another run brought back, cut to the same fields as in the run's Outputs tab. */
function prunedParts(
  { rows, groups }: PrunedOutput,
  label?: string,
): Array<ResultPart> {
  const values = valuesPart(rows.map(([key, value]) => [key, shown(value)]));
  return [
    ...(values ? [{ ...values, label }] : []),
    ...groups.flatMap(({ title, output }) =>
      prunedParts(output, label ? `${label} · ${title}` : title),
    ),
  ];
}

function childOutputs(
  output: Record<string, unknown>,
  hidesValues: boolean,
): Array<ResultPart> {
  if (isTruncationMarker(output.outputs)) {
    return partsOf(textPart(TOO_LARGE));
  }
  const { entries } = keptFields(recordOf(output.outputs));
  const outputs = Object.fromEntries(entries);
  return prunedParts(
    pruneBlockOutput("workflow_trigger", {
      ...output,
      outputs: hidesValues ? withDots(outputs) : outputs,
    }),
  );
}

export const readStartedAgent: BlockReader = ({ block, hidesValues }) => {
  const output = recordOf(block.output);
  const runId = textOf(output.workflow_run_id);
  const made = childOutputs(output, hidesValues);
  return {
    sentence:
      block.status === Status.Completed
        ? "outputs" in output
          ? "The agent finished"
          : "The agent was started"
        : undefined,
    link: runId ? { label: "Open the run", href: `/runs/${runId}` } : null,
    made,
    dotted: hidesValues && holdsDots(made),
  };
};

/** An App Action that the server ran as another kind of block has that kind's output. */
function readerForShape(output: unknown): BlockReader | null {
  if (readSendEmailOutput(output)) return readSentEmail;
  if (isRecord(output)) {
    if ("matched_count" in output) return readInbox;
    if ("spreadsheet_id" in output) {
      return "rows_written" in output || "write_mode" in output
        ? readSheetWrite
        : readSheet;
    }
    return "downloaded_file_urls" in output ? readDownload : null;
  }
  const addresses = listOf(output);
  return addresses.length > 0 &&
    addresses.every((item) => /^[a-z][a-z0-9]*:\/\//i.test(textOf(item) ?? ""))
    ? readUpload
    : null;
}

export const readAppAction: BlockReader = (source) => {
  const { block, action, inputs } = source;
  const completed = block.status === Status.Completed;
  const read = readerForShape(block.output);
  const { entries, total } = keptFields(recordOf(inputs?.inputs));
  const given = partsOf(valuesPart(entries, total));
  // Only an email and a sheet write have something to say after a failure.
  if (
    read &&
    (completed || read === readSentEmail || read === readSheetWrite)
  ) {
    const reading = read(source);
    return reading.given?.length ? reading : { ...reading, given };
  }
  // A download can fail on one file and still have the others.
  if (read === readDownload) return { given, made: readDownload(source).made };
  return {
    tag: completed ? "Done" : null,
    sentence: completed
      ? action
        ? `${action.name} completed in ${action.app}`
        : NOTHING_TOLD.done
      : undefined,
    given,
    made: contentOf(block.output)?.parts ?? [],
  };
};
