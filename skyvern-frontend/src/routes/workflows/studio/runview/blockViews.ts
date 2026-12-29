import { ActionTypes, Status } from "@/api/types";
import { statusIsAFailureType, statusIsFinalized } from "@/routes/tasks/types";

import {
  isBlockItem,
  type WorkflowRunBlock,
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
import { failureOf } from "./blockFailure";
import * as readers from "./blockReaders";
import {
  type BlockReader,
  type BlockReading,
  type BlockSource,
  type BlockView,
  contentOf,
  counted,
  listOf,
  recordOf,
  shown,
  textOf,
} from "./blockResult";
import { withFileNames } from "./variableRunValue";

const readRounds: BlockReader = ({ block, children }) => {
  const rounds = getLoopIterationGroups(children).map(({ index, items }) => ({
    index: index ?? 0,
    newest: items.find(isBlockItem),
    status: aggregateIterationStatus(items),
  }));
  const planned = Array.isArray(block.loop_values)
    ? keptItems(block.loop_values).total
    : null;
  const failed = rounds.filter(({ status }) => status === Status.Failed).length;
  const ran = planned
    ? `${rounds.length} of ${counted(planned, "iteration")} ran`
    : `${counted(rounds.length, "iteration")} ran`;
  const values = listOf(block.loop_values);
  // A stored file's address carries a signature, so it is shown by its name.
  const titleOf = (value: unknown) => runValueText(withFileNames(shown(value)));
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
              rows: rounds.map(({ index, newest, status }) => ({
                lead: String(index + 1),
                title:
                  titleOf(values[index]) ??
                  titleOf(newest?.block.current_value) ??
                  `Iteration ${index + 1}`,
                side: newest ? blockTag(newest.block) : null,
                status,
                iteration: index,
              })),
            },
          ],
  };
};

type BlockKind = {
  read: BlockReader;
  // What the big pane shows in place of the result: the browser, the browser only for a block that acted in it,
  // or the pages of the file that the block saved.
  pane?: "browser" | "acted" | "pages";
  // The reader also has something to say about a block that did not finish.
  whenFailed?: true;
  // The server keeps what this kind of block was given, with its placeholders filled in.
  storesInputs?: true;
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
  file_download: { read: readers.readDownload, pane: "pages" },
  print_page: { read: readers.readPrintedPage, pane: "pages" },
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
  code: { read: readers.readCode, pane: "acted", whenFailed: true },
  agent_step: {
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
    read: readers.readValidation,
    pane: "browser",
    whenFailed: true,
  },
  human_interaction: {
    read: readers.readApproval,
    pane: "browser",
    whenFailed: true,
    storesInputs: true,
  },
  terminate: { read: readers.readTerminate, pane: "browser", whenFailed: true },
  wait: { read: readers.readWait, pane: "browser" },
  extraction: { read: readers.readExtraction, pane: "browser" },
  login: { read: readers.readBrowserBlock, pane: "browser" },
  navigation: { read: readers.readBrowserBlock, pane: "browser" },
  task: { read: readers.readBrowserBlock, pane: "browser" },
  task_v2: { read: readers.readBrowserBlock, pane: "browser" },
  action: { read: readers.readBrowserBlock, pane: "browser" },
  goto_url: { read: readers.readBrowserBlock, pane: "browser" },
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

export function paneOf(
  block: WorkflowRunBlock,
  definition: WorkflowBlock | null,
): "result" | "browser" | "pages" {
  const kind = kindOf(block);
  if (!kind) return "browser";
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
    tag: reading.tag ?? null,
    sentence,
    detail,
    failed,
    name: reading.name ?? null,
    given: reading.given ?? [],
    made: reading.made ?? [],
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
          sentence: removed
            ? "The output was removed by data retention"
            : "The output is too large to show",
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
    const sentence =
      known.sentence ??
      (canceled ? null : "No output was saved for this block");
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
  });
  return view?.tag ?? null;
}
