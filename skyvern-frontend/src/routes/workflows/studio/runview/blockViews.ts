import { ActionTypes, Status } from "@/api/types";
import { statusIsAFailureType, statusIsFinalized } from "@/routes/tasks/types";

import {
  isBlockItem,
  type WorkflowRunBlock,
  type WorkflowRunTimelineItem,
} from "../../types/workflowRunTypes";
import type {
  WorkflowBlock,
  WorkflowBlockType,
} from "../../types/workflowTypes";
import {
  isTruncationMarker,
  keptItems,
} from "../../workflowRun/responseValueCaps";
import { SCRUBBED_VALUE } from "../../workflowRun/secretMarkers";
import {
  aggregateIterationStatus,
  getLoopIterationGroups,
} from "../../workflowRun/workflowTimelineUtils";
import { runValueText } from "../runProjections";
import { failureLine, failureOf } from "./blockFailure";
import * as readers from "./blockReaders";
import {
  AMOUNT,
  type BlockReader,
  type BlockReading,
  type BlockSource,
  type BlockView,
  contentOf,
  counted,
  DATE,
  listOf,
  NOTHING_TOLD,
  recordOf,
  shown,
  textOf,
} from "./blockResult";
import { failedBlockRuns } from "./failingBlock";
import { withFileNames } from "./variableRunValue";

type Cell = { text: string; words: boolean; money: boolean };

/** What a row's fields say. A stored file's address carries a signature, so it is shown by its name. */
function cellsOf(value: unknown): Map<string, Cell> {
  const row = shown(value);
  const entries =
    typeof row === "object" && row !== null ? Object.entries(row) : [];
  return new Map(
    entries.flatMap<[string, Cell]>(([key, item]) => {
      const named = withFileNames(item);
      const text = typeof named === "number" ? String(named) : textOf(named);
      if (!text) return [];
      const amount = AMOUNT.test(text);
      return [
        [
          key,
          {
            text,
            words: named === item && !amount && !DATE.test(text),
            money: amount && !/^\d+$/.test(text),
          },
        ],
      ];
    }),
  );
}

/**
 * What a loop over a table's rows calls its rounds: the words that tell the rows apart best, and up to two more
 * fields while rounds share a name. The one that differs the most stands first, and an amount stands last.
 */
function rowTitles(values: Array<unknown>): Array<string | null> {
  const rows = values.map(cellsOf);
  const titlesBy = (fields: Array<{ key: string }>) =>
    rows.map((row) =>
      fields.flatMap(({ key }) => row.get(key)?.text ?? []).join(" · "),
    );
  const differentBy = (fields: Array<{ key: string }>) =>
    new Set(titlesBy(fields)).size;
  const fields = [...new Set(rows.flatMap((row) => [...row.keys()]))]
    .map((key) => {
      const cells = rows.flatMap((row) => row.get(key) ?? []);
      const different = new Set(cells.map(({ text }) => text)).size;
      const words =
        cells.filter((cell) => cell.words).length * 2 > cells.length;
      return {
        key,
        different,
        words,
        telling: words && different > 1,
        named: /(name|title|label)$/i.test(key),
        money: !words && cells.some((cell) => cell.money),
      };
    })
    .sort(
      (a, b) =>
        Number(b.telling) - Number(a.telling) ||
        b.different - a.different ||
        Number(b.named) - Number(a.named) ||
        Number(b.words) - Number(a.words) ||
        Number(a.money) - Number(b.money),
    );
  let picked = fields.slice(0, 1);
  while (picked.length < 3 && differentBy(picked) < rows.length) {
    const best = fields
      .map((field) => [...picked, field])
      .map((all) => ({ all, different: differentBy(all) }))
      .reduce((a, b) => (b.different > a.different ? b : a), {
        all: picked,
        different: differentBy(picked),
      });
    if (best.all === picked) break;
    picked = best.all;
  }
  const titles = titlesBy(
    [...picked].sort(
      (a, b) => Number(a.money) - Number(b.money) || b.different - a.different,
    ),
  );
  return rows.map(
    (row, index) =>
      titles[index] ||
      (fields.flatMap(({ key }) => row.get(key)?.text ?? [])[0] ?? null),
  );
}

// Each row of the timeline asks for its round's name again on every render.
const knownTitles = new WeakMap<Array<unknown>, Array<string | null>>();

export function loopIterationTitle(
  loop: WorkflowRunBlock,
  index: number,
  items: Array<WorkflowRunTimelineItem>,
): string | null {
  const list = loop.loop_values;
  const values = listOf(list);
  const value = withFileNames(shown(values[index]));
  if (list && value !== null && typeof value === "object") {
    const titles = knownTitles.get(list) ?? rowTitles(values);
    knownTitles.set(list, titles);
    return titles[index] ?? null;
  }
  const title = runValueText(value);
  if (title) return title;
  // The timeline and the result pane receive the steps in opposite orders.
  const newest = items
    .filter(isBlockItem)
    .reduce<WorkflowRunBlock | null>(
      (latest, { block }) =>
        !latest || block.created_at > latest.created_at ? block : latest,
      null,
    );
  const fallback = newest?.current_value;
  const start = fallback?.trimStart()[0];
  if (start === "{" || start === "[") return null;
  return runValueText(withFileNames(fallback));
}

const readRounds: BlockReader = (source) => {
  const { block, children } = source;
  const rounds = getLoopIterationGroups(children).map(({ index, items }) => {
    const status = aggregateIterationStatus(items);
    const failedStep =
      status === Status.Failed
        ? failedBlockRuns(items)
            .reverse()
            .find(
              (step) =>
                textOf(step.failure_reason) ??
                textOf(recordOf(shown(step.output)).reason),
            )
        : null;
    return {
      index: index ?? 0,
      newest: items.find(isBlockItem),
      title: loopIterationTitle(block, index ?? 0, items),
      text: failedStep
        ? failureLine({
            ...source,
            block: failedStep,
            definition: null,
            inputs: null,
            file: null,
          })
        : null,
      status,
    };
  });
  const planned = Array.isArray(block.loop_values)
    ? keptItems(block.loop_values).total
    : null;
  const failed = rounds.filter(({ status }) => status === Status.Failed).length;
  const ran = planned
    ? `${rounds.length} of ${counted(planned, "iteration")} ran`
    : `${counted(rounds.length, "iteration")} ran`;
  return {
    sentence:
      rounds.length === 0
        ? "No iterations"
        : `${ran}${failed > 0 ? `, ${failed} failed` : ""}`,
    made:
      rounds.length === 0
        ? []
        : [
            {
              kind: "rows",
              total: rounds.length,
              rows: rounds.map(({ index, newest, status, title, text }) => ({
                lead: String(index + 1),
                title: title ?? `Iteration ${index + 1}`,
                text,
                side: newest ? blockTag(newest.block) : null,
                status,
                iteration: index,
              })),
            },
          ],
  };
};

export type ResultDrawingName =
  | "browserTask"
  | "action"
  | "agent"
  | "check"
  | "answer"
  | "page"
  | "wait"
  | "stop"
  | "file";

export type ResultFrame = {
  picture: "Browser" | "Page" | null;
  empty?: string;
  draw?: ResultDrawingName;
  always?: true;
  script?: true;
};

/** A round of a loop opens on one of its steps, of any kind, with the page beside it. */
export const ROUND_FRAME: ResultFrame = { picture: "Browser" };

type BlockKind = {
  frame?: ResultFrame;
  read: BlockReader;
  // What the big pane shows in place of the result: the browser, the browser only for a block that acted in it,
  // or the pages of the file that the block saved.
  pane?: "browser" | "acted" | "pages";
  // The reader also has something to say about a block that did not finish.
  whenFailed?: true;
  // The server keeps what this kind of block was given, with its placeholders filled in.
  storesInputs?: true;
};

const browserTask: BlockKind = {
  frame: { picture: "Browser", draw: "browserTask" },
  read: readers.readBrowserBlock,
  pane: "browser",
};

// Every kind of block, once. A new kind needs its line here and nothing else.
const BLOCK_KINDS: Record<WorkflowBlockType, BlockKind> = {
  pdf_parser: { read: readers.readParsedFile },
  file_url_parser: { read: readers.readParsedFile },
  google_sheets_read: { read: readers.readSheet },
  google_sheets_write: {
    read: readers.readSheetWrite,
    whenFailed: true,
    storesInputs: true,
  },
  powerbi_query: { read: readers.readPowerBi },
  file_download: {
    frame: { picture: "Browser", draw: "file" },
    read: readers.readDownload,
    pane: "pages",
  },
  print_page: {
    frame: { picture: "Browser", draw: "file" },
    read: readers.readPrintedPage,
    pane: "pages",
  },
  file_upload: { read: readers.readUpload },
  upload_to_s3: { read: readers.readUpload },
  download_to_s3: { read: readers.readUpload },
  pdf_fill: { read: readers.readFilledPdf },
  split_pdf: { read: readers.readSplitPdf },
  data_export: { read: readers.readExport },
  send_email: {
    read: readers.readSentEmail,
    whenFailed: true,
    storesInputs: true,
  },
  email_inbox: { read: readers.readInbox },
  code: {
    read: readers.readCode,
    pane: "acted",
    whenFailed: true,
    frame: { picture: "Browser", empty: "Nothing returned", script: true },
  },
  agent_step: {
    frame: { picture: "Browser", draw: "agent" },
    read: readers.readAgent,
    pane: "acted",
    whenFailed: true,
    storesInputs: true,
  },
  http_request: { read: readers.readHttp, whenFailed: true },
  text_prompt: { read: readers.readTextPrompt, storesInputs: true },
  web_search: { read: readers.readSearch },
  integration_action: {
    read: readers.readAppAction,
    whenFailed: true,
    storesInputs: true,
  },
  workflow_trigger: { read: readers.readStartedAgent, whenFailed: true },
  for_loop: { read: readRounds, whenFailed: true },
  while_loop: { read: readRounds, whenFailed: true },
  conditional: { read: readers.readDecision, whenFailed: true },
  validation: {
    frame: { picture: "Page", draw: "check" },
    read: readers.readValidation,
    pane: "browser",
    whenFailed: true,
  },
  human_interaction: {
    frame: { picture: "Browser", draw: "answer", always: true },
    read: readers.readApproval,
    pane: "browser",
    whenFailed: true,
    storesInputs: true,
  },
  terminate: {
    frame: { picture: "Browser", draw: "stop" },
    read: readers.readTerminate,
    pane: "browser",
    whenFailed: true,
  },
  wait: {
    frame: { picture: null, draw: "wait" },
    read: readers.readWait,
    pane: "browser",
  },
  extraction: {
    read: readers.readExtraction,
    pane: "browser",
    frame: { picture: "Page", empty: "Nothing found" },
  },
  login: browserTask,
  navigation: browserTask,
  task: browserTask,
  task_v2: { read: readers.readBrowserBlock, pane: "browser" },
  action: browserTask,
  goto_url: {
    frame: { picture: null, draw: "page" },
    read: readers.readBrowserBlock,
    pane: "browser",
  },
  computer_use: { read: readers.readBrowserBlock, pane: "browser" },
};

function kindOf({
  block_type,
  output,
}: WorkflowRunBlock): BlockKind | undefined {
  // The App Action that saves a website's downloads runs a File Download block, and has that block's output.
  if (block_type === "integration_action" && "task_id" in recordOf(output)) {
    return BLOCK_KINDS.file_download;
  }
  // The server can know a kind of block that this page does not know yet.
  return BLOCK_KINDS[block_type];
}

export function storesInputs(block: WorkflowRunBlock): boolean {
  return kindOf(block)?.storesInputs ?? false;
}

export function frameOf(block: WorkflowRunBlock): ResultFrame | undefined {
  const frame = kindOf(block)?.frame;
  return (frame?.always &&
    (block.status === Status.Running ||
      block.status === Status.Paused ||
      block.status === Status.Canceled)) ||
    block.status === Status.Completed ||
    (block.status && statusIsAFailureType({ status: block.status }))
    ? frame
    : undefined;
}

export function paneOf(
  block: WorkflowRunBlock,
  definition: WorkflowBlock | null,
): "result" | "browser" | "pages" {
  const kind = kindOf(block);
  if (!kind) return "browser";
  if (frameOf(block)) return "result";
  if (kind.pane !== "acted") return kind.pane ?? "result";
  // The server lists an error in the code as an action, too, and that one never touched the page.
  const acted = block.actions?.some(
    ({ action_type }) => action_type !== ActionTypes.NullAction,
  );
  // A failure can come before the first recorded action, but not in the browser when the code never uses the page.
  const failedInBrowser =
    block.status !== null &&
    statusIsAFailureType({ status: block.status }) &&
    !(definition?.block_type === "code" && !definition.code.includes("page"));
  return acted || failedInBrowser ? "browser" : "result";
}

function viewOf(
  reading: BlockReading,
  {
    sentence,
    detail,
    failed,
  }: Pick<BlockView, "sentence" | "detail" | "failed">,
): BlockView {
  return {
    ...("value" in reading ? { value: reading.value } : {}),
    decidedBy: reading.decidedBy,
    tag: reading.tag ?? null,
    sentence,
    detail,
    failed,
    name: reading.name ?? null,
    given: reading.given ?? [],
    made: reading.made ?? [],
    dotted: reading.dotted ?? false,
    pages: reading.pages ?? [],
    link: reading.link ?? null,
  };
}

function readingOf(kind: BlockKind, source: BlockSource): BlockReading {
  try {
    return kind.read(source);
  } catch (error) {
    // A site, a file, or a person's code made the output, and no form of it may take the run page down.
    console.error("The output of a block could not be read", error);
    const { output, status } = source.block;
    const content = status === Status.Completed ? contentOf(output) : null;
    return content
      ? { sentence: `${content.size} returned`, made: content.parts }
      : {};
  }
}

/** The result of a finished block. Null for a block that has none, such as one that was skipped. */
export function resolveBlockView(source: BlockSource): BlockView | null {
  const { block } = source;
  const kind = kindOf(block);
  if (
    !kind ||
    block.status === null ||
    !statusIsFinalized({ status: block.status })
  ) {
    return null;
  }
  const failed = statusIsAFailureType({ status: block.status });
  const removed = block.output === SCRUBBED_VALUE;
  if (removed || isTruncationMarker(block.output)) {
    if (!failed) {
      return viewOf(
        {},
        {
          sentence: removed ? NOTHING_TOLD.removed : NOTHING_TOLD.tooLarge,
          detail: null,
          failed: false,
        },
      );
    }
    return resolveBlockView({ ...source, block: { ...block, output: null } });
  }

  const reading = readingOf(kind, source);
  const { given, link, pages, made } = reading;
  const withoutResult: BlockReading = {
    given,
    link,
    pages,
    // A block can save files and then fail.
    made: made?.filter((part) => part.kind === "files"),
  };
  if (!failed) {
    const canceled = block.status === Status.Canceled;
    if (canceled && !kind.whenFailed) return null;
    // These kinds have only their output to speak from, so "No rows" would be a guess without one.
    const known =
      block.output || kind.pane || kind.whenFailed ? reading : withoutResult;
    const sentence = known.sentence ?? (canceled ? null : NOTHING_TOLD.missing);
    return sentence
      ? viewOf(known, { sentence, detail: known.detail ?? null, failed: false })
      : null;
  }

  const failure = failureOf(source);
  const known = kind.whenFailed ? reading : withoutResult;
  const reason = known.sentence
    ? textOf(block.failure_reason)
    : [known.detail, failure.detail].filter(Boolean).join("\n") || null;
  return viewOf(known, {
    sentence: known.sentence ?? failure.sentence,
    detail:
      known.sentence && known.detail !== undefined ? known.detail : reason,
    failed: known.failed ?? true,
  });
}

export function blockTag(block: WorkflowRunBlock): string | null {
  const view = resolveBlockView({
    block,
    definition: null,
    children: [],
    inputs: null,
    file: null,
    action: null,
    runFileUrls: [],
    parameters: [],
    mailboxNeedsReconnect: false,
    network: null,
    hidesValues: true,
  });
  return view?.tag ?? null;
}
