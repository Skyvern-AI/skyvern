import { Status } from "@/api/types";

import {
  describeCodeBlockFailure,
  formatCodeBlockErrorCode,
} from "../../workflowRun/codeBlockFailure";
import { formatFailureReason } from "../../workflowRun/failureReasonFormat";
import {
  type BlockSource,
  hostOf,
  httpStatusText,
  inWords,
  recordOf,
  settingsOf,
  textOf,
} from "./blockResult";
import { codeFailureAdvice } from "./failureTips";
import { plainCodeError } from "./plainCodeError";

type BlockFailure = { sentence: string; detail: string | null };

function fileIn({ file }: BlockSource): string {
  return file?.name ?? "The file";
}

export function requestedHost(source: BlockSource): string {
  const { request_url: requested } = recordOf(source.block.output);
  return hostOf(requested) ?? hostOf(settingsOf(source).url) ?? "the server";
}

function answerTime(source: BlockSource): string {
  const { timeout_seconds: seconds } = settingsOf(source);
  return typeof seconds === "number" ? `within ${inWords(seconds)}` : "in time";
}

// The reasons that the server writes in its own words, and what they say to a person.
const KNOWN_REASONS: Array<
  [RegExp, (source: BlockSource, found: string) => string]
> = [
  [
    /^Failed to download or validate file:[\s\S]*(is not a valid pdf)/i,
    (source) => `${fileIn(source)} is not a valid PDF`,
  ],
  [
    /^(Failed to download or validate) file:/i,
    (source) => `${fileIn(source)} could not be opened`,
  ],
  [
    /^Failed to parse (.{1,40}) file:/i,
    (source) => `${fileIn(source)} could not be read`,
  ],
  [
    /^Unsupported file type: (\S+)/i,
    (_, type) => `Files of the type ${type} cannot be read`,
  ],
  [
    /^(Failed to extract data with AI):/i,
    ({ file }) =>
      `The values could not be read from ${file?.name ?? "the file"}`,
  ],
  [
    /^HTTP (\d{3})\b/,
    (source, status) =>
      `${httpStatusText(Number(status))} from ${requestedHost(source)}`,
  ],
  [
    /^Request timed out after (\d+)/i,
    (source, seconds) =>
      `No answer from ${requestedHost(source)} after ${inWords(Number(seconds))}`,
  ],
  [
    /(No conditional branch matched and no default branch configured)/i,
    () => "No condition was true, and there is no Else",
  ],
  [
    /Reached max_loop_iterations limit of (\d+)/i,
    (_, limit) => `The loop stopped at its limit of ${limit} iterations`,
  ],
  [
    /Reached max_steps_per_iteration limit of (\d+)/i,
    (_, limit) => `An iteration stopped at its limit of ${limit} steps`,
  ],
  [
    /(Timeout elapsed with no human interaction)/i,
    (source) => `Nobody answered ${answerTime(source)}`,
  ],
];

function withoutReason(status: Status | null): string {
  if (status === Status.TimedOut) return "The block ran out of time";
  if (status === Status.Terminated) return "The block ended the run";
  return "The block failed and gave no reason";
}

// The headings of an error in the code that say nothing about its cause.
const GENERAL_HEADINGS = ["unspecified", "user_code_error"].map(
  formatCodeBlockErrorCode,
);

/** The line of the script that failed. Null if this version's script no longer shows it, as after a repair. */
export function failedLineOf(
  script: string | null | undefined,
  line: number | null,
  sourceLine: string | null,
): string | null {
  const text = line && script?.split(/\r\n?|\n/)[line - 1]?.trim();
  if (!text) return null;
  // The server keeps 300 characters of the line, and nothing of a line that a value was filled into.
  const same = sourceLine
    ? text.slice(0, 300).trim() === sourceLine.trim()
    : text.includes("{{");
  return same ? text : null;
}

/** Why a step failed, in one line. */
export function failureLine(source: BlockSource): string {
  const { sentence } = failureOf(source);
  if (!GENERAL_HEADINGS.includes(sentence)) return sentence;
  const [, own] =
    /(?:Reason: |CodeBlock failed with )(.+)/.exec(
      source.block.failure_reason ?? "",
    ) ?? [];
  return own?.replace(/[:\s]+$/, "") || sentence;
}

export function failureOf(source: BlockSource): BlockFailure {
  const { block } = source;
  const reason =
    textOf(block.failure_reason) ?? textOf(recordOf(block.output).reason);
  const inCode = describeCodeBlockFailure(block);
  if (inCode && !source.mailboxNeedsReconnect) {
    const script = textOf(settingsOf(source).code);
    const line = inCode.sourceLine ?? failedLineOf(script, inCode.line, null);
    return {
      sentence: plainCodeError(inCode, line),
      detail: codeFailureAdvice(inCode, source.network),
    };
  }
  if (!reason) return { sentence: withoutReason(block.status), detail: null };
  // A lost inbox is not the code's fault, so the heading is the error's own sentence, not the classifier's title.
  if (inCode?.message) {
    return {
      sentence: formatFailureReason(inCode.message).headline,
      detail: reason,
    };
  }
  for (const [pattern, say] of KNOWN_REASONS) {
    const found = pattern.exec(reason)?.[1];
    if (found) return { sentence: say(source, found), detail: reason };
  }
  const { headline, detail } = formatFailureReason(reason);
  return { sentence: headline, detail };
}
