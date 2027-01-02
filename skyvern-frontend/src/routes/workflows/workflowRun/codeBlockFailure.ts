import { Status, type ActionsApiResponse } from "@/api/types";
import { isRecord } from "@/util/utils";

import {
  isBlockItem,
  type WorkflowRunBlock,
  type WorkflowRunTimelineItem,
} from "../types/workflowRunTypes";

export type CodeBlockRecovery = "fix" | "retry" | "either";

export type CodeBlockFailureKind =
  | "declared"
  | "user-code"
  | "browser"
  | "infrastructure"
  | "limit"
  | "cancelled";

export type CodeBlockFailure = {
  kind: CodeBlockFailureKind;
  // The runner error code, or the workflow's own code for a declared error.
  code: string | null;
  title: string;
  guidance: string;
  line: number | null;
  // Which recovery the run surfaces. A sandbox fault or a busy runner says
  // nothing about the code, so offering to fix the code there sends the user
  // rewriting something that was never wrong; a NameError, conversely, will
  // raise again on every retry.
  recovery: CodeBlockRecovery;
  // From output.code_failure, which rows written before it existed lack. Never parsed out of the reason.
  message: string | null;
  exceptionClass: string | null;
  sourceLine: string | null;
  // The proxy gave the browser no connection to the website.
  tunnelFailed: boolean;
};

export type RunCodeBlockFailure = CodeBlockFailure & {
  workflowRunBlockId: string;
};

type CodeBlockFailureTemplate = Omit<
  CodeBlockFailure,
  "code" | "line" | "message" | "exceptionClass" | "sourceLine" | "tunnelFailed"
>;

const INFRASTRUCTURE: CodeBlockFailureTemplate = {
  kind: "infrastructure",
  title: "The code sandbox failed before the block finished",
  guidance:
    "This is a Skyvern-side fault, not a problem with the block's code. Retry the run, and reach out if it keeps happening.",
  recovery: "retry",
};

const PAGE_OPERATION_LIMIT: CodeBlockFailureTemplate = {
  kind: "limit",
  title: "The block used too many browser operations",
  guidance:
    "This block issued more browser operations in a single run than the per-run limit allows. Fix with Ember can split the work across several runs or narrow what each run processes.",
  recovery: "fix",
};

// Keyed by CodeBlockRunErrorCode (codeblock/codeblock_runner.py), which the API
// returns verbatim in each block's error_codes.
const FAILURE_TEMPLATES: Record<string, CodeBlockFailureTemplate> = {
  user_code_error: {
    kind: "user-code",
    title: "The block's code raised an error",
    guidance:
      "The block's code stopped on an error it raised, so rerunning it unchanged fails the same way. Fix with Ember reads this run and repairs the block.",
    recovery: "fix",
  },
  insecure_code_detected: {
    kind: "user-code",
    title: "The code used a blocked operation",
    guidance:
      "Code blocks run in a locked-down sandbox, and this operation is not allowed there. Fix with Ember can replace the step with a supported Skyvern helper.",
    recovery: "fix",
  },
  unsupported_page_operation: {
    kind: "user-code",
    title: "The code called an unsupported browser operation",
    guidance:
      "Only the page operations Skyvern proxies into the sandbox are available. Fix with Ember can switch the step to a supported page method or a browser block.",
    recovery: "fix",
  },
  page_operation_limit_exceeded: PAGE_OPERATION_LIMIT,
  unsupported_skyvern_helper: {
    kind: "user-code",
    title: "The code called an unsupported Skyvern helper",
    guidance:
      "Only the helpers Skyvern proxies into the sandbox are available, and this one is not among them. Fix with Ember can switch it to a supported helper.",
    recovery: "fix",
  },
  browser_operation_failed: {
    kind: "browser",
    title: "A browser operation failed",
    guidance:
      "The page did not respond as the code expected — the site may be blocking the browser, or the element may not have loaded. Check this block's screenshot, then retry, or use Fix with Ember if the page has changed.",
    recovery: "either",
  },
  browser_disconnected: {
    kind: "browser",
    title: "The browser disconnected mid-block",
    guidance:
      "The browser session ended while the code was running, so the block could not finish. Retry the run.",
    recovery: "retry",
  },
  timeout: {
    kind: "limit",
    title: "The code block ran out of time",
    guidance:
      "It hit the code block time limit. Retry if the site was slow. If the block works through a list of items, Fix with Ember can process them in smaller batches or one at a time, or split the work across blocks, so each part finishes within the limit.",
    recovery: "either",
  },
  output_limit_exceeded: {
    kind: "limit",
    title: "The block returned too much data",
    guidance:
      "The block returned more data than can be passed on. Fix with Ember can trim it to the fields the next block needs.",
    recovery: "fix",
  },
  result_limit_exceeded: {
    kind: "limit",
    title: "The block returned too much data",
    guidance:
      "The block returned more data than can be passed on. Fix with Ember can trim it to the fields the next block needs.",
    recovery: "fix",
  },
  memory_limit_exceeded: {
    kind: "limit",
    title: "The block ran out of memory",
    guidance:
      "The block's data did not fit in the sandbox's memory. Fix with Ember can give data that is filled into the block's code to the block as an input, process it in smaller batches, or return fewer fields.",
    recovery: "fix",
  },
  parameter_reassembly_memory_limit_exceeded: {
    ...INFRASTRUCTURE,
    title: "The code sandbox ran out of memory while receiving inputs",
    guidance:
      "Retry the run. If it keeps happening, have an earlier block pass in less data to this block.",
  },
  busy: {
    kind: "infrastructure",
    title: "All code sandboxes were busy",
    guidance:
      "Every code sandbox stayed busy with other runs, so this block never started. Retry the run, or start fewer runs at once.",
    recovery: "retry",
  },
  cancelled: {
    kind: "cancelled",
    title: "The code block was cancelled",
    guidance: "The run stopped before the block finished.",
    recovery: "retry",
  },
  runner_unavailable: {
    ...INFRASTRUCTURE,
    title: "The code sandbox was unreachable",
  },
  code_block_browser_not_acquired: {
    ...INFRASTRUCTURE,
    title: "The block's browser could not be obtained",
    guidance:
      "The code never ran, so this is a Skyvern-side fault, not a problem with the block's code. Retry the run, and reach out if it keeps happening.",
  },
  code_block_browser_capture_failed: {
    ...INFRASTRUCTURE,
    title: "The block's browser could not capture downloads",
    guidance:
      "The browser's download capture failed before the code ran, so this is a Skyvern-side fault, not a problem with the block's code. Retry the run, and reach out if it keeps happening.",
  },
  code_block_browser_access_refused: {
    kind: "infrastructure",
    title: "The run was not allowed to use the browser",
    guidance:
      "The code never ran: this run is not allowed to use the browser's saved credentials or profile. Check who can use them, then run it again.",
    recovery: "retry",
  },
  protocol_error: INFRASTRUCTURE,
  internal_error: INFRASTRUCTURE,
  child_exited: INFRASTRUCTURE,
  child_no_request: INFRASTRUCTURE,
  child_malformed_request: INFRASTRUCTURE,
  parameter_transfer_failed: {
    ...INFRASTRUCTURE,
    title: "The block's inputs could not be transferred",
    guidance:
      "The block's inputs could not be transferred to the sandbox safely. This is a Skyvern-side transport fault, not the block's code — retry, and reach out if it keeps happening.",
  },
  parameter_limit_exceeded: {
    kind: "limit",
    title: "The block's code or inputs are too large",
    guidance:
      "Too much data is filled into the block's code, or its inputs are too large. Fix with Ember can give the data to the block as an input, or have an earlier block pass in less data.",
    recovery: "fix",
  },
  unspecified: {
    kind: "user-code",
    title: "The code block failed",
    guidance:
      "The block's code stopped without a recognized cause. Retry it, or use Fix with Ember to diagnose the run.",
    recovery: "either",
  },
};

// The inline engine and older runs persist prose without an error code, so the
// reason text is the only signal. These patterns match the wording emitted by
// skyvern/forge/sdk/workflow/models/block.py and codeblock/workflow.py; keep
// them in step with those strings.
const REASON_PATTERNS: Array<{ pattern: RegExp; code: string }> = [
  { pattern: /insecure code detected/i, code: "insecure_code_detected" },
  {
    pattern: /unsupported browser operation/i,
    code: "unsupported_page_operation",
  },
  {
    pattern: /unsupported Skyvern helper/i,
    code: "unsupported_skyvern_helper",
  },
  { pattern: /browser operation failed/i, code: "browser_operation_failed" },
  { pattern: /browser disconnected/i, code: "browser_disconnected" },
  { pattern: /timed out|TimeoutError/i, code: "timeout" },
  { pattern: /already executing another CodeBlock/i, code: "busy" },
  { pattern: /runner is unavailable/i, code: "runner_unavailable" },
  {
    pattern: /runner failed before completing|sandbox process exited/i,
    code: "internal_error",
  },
  {
    pattern: /exceeded the configured size limit/i,
    code: "output_limit_exceeded",
  },
  {
    pattern: /exceeded the configured memory limit/i,
    code: "memory_limit_exceeded",
  },
  { pattern: /was cancelled/i, code: "cancelled" },
];

// Two ErrorCode states the inline engine reports as prose with no error code of
// its own, and which the generic templates would describe misleadingly.
const REASON_ONLY_FAILURES: Array<{
  pattern: RegExp;
  template: CodeBlockFailureTemplate;
}> = [
  {
    pattern: /ErrorCode is not declared in the effective error_code_mapping/i,
    template: {
      kind: "user-code",
      title: "The block raised an undeclared error code",
      guidance:
        "ErrorCode() was raised with a code that is not in the workflow's error code mapping, so it could not be reported as a workflow error. Fix with Ember can declare the code or raise one that is already declared.",
      recovery: "fix",
    },
  },
  {
    pattern: /CodeBlock raised a declared error/i,
    template: {
      kind: "declared",
      title: "The block raised a declared error",
      guidance:
        "The block stopped deliberately on an error code from the workflow's error code mapping.",
      recovery: "retry",
    },
  },
  // The inline engine's "CodeBlock failed with X inside Skyvern" is block machinery
  // failing around the user's code, so the named exception is not one their code raised.
  // Anchored: a user exception message can contain the same words.
  {
    pattern:
      /^CodeBlock failed(?: with [A-Za-z_][A-Za-z0-9_]*)? inside Skyvern\b/,
    template: INFRASTRUCTURE,
  },
];

const EXCEPTION_NAME_PATTERNS = [
  /CodeBlock failed with ([A-Za-z_][A-Za-z0-9_]*)/,
  /Reason: ([A-Za-z_][A-Za-z0-9_]*(?:Error|Exception))\b/,
];

function exceptionName(reason: string): string | null {
  for (const pattern of EXCEPTION_NAME_PATTERNS) {
    const match = reason.match(pattern);
    if (match?.[1] && match[1] !== "ErrorCode") {
      return match[1];
    }
  }
  return null;
}

function lineFromReason(reason: string): number | null {
  const match =
    reason.match(
      /^CodeBlock failed(?: with [A-Za-z_][A-Za-z0-9_]*)? inside Skyvern while running line (\d+)\b/,
    ) ?? reason.match(/\bat line (\d+)\b/);
  if (!match?.[1]) {
    return null;
  }
  const line = Number.parseInt(match[1], 10);
  return Number.isFinite(line) && line > 0 ? line : null;
}

function codeFailureFacts(output: WorkflowRunBlock["output"]): {
  message: string | null;
  exceptionClass: string | null;
  line: number | null;
  sourceLine: string | null;
} {
  const facts: Record<string, unknown> =
    isRecord(output) && isRecord(output.code_failure)
      ? output.code_failure
      : {};
  const text = (value: unknown) =>
    typeof value === "string" && value.trim() ? value.trim() : null;
  return {
    message: text(facts.message),
    exceptionClass: text(facts.exception_class),
    line: typeof facts.line === "number" && facts.line > 0 ? facts.line : null,
    sourceLine: text(facts.source_line),
  };
}

export function actionCodeLine(action: ActionsApiResponse): number | null {
  const output = action.output;
  if (!output || typeof output !== "object" || Array.isArray(output)) {
    return null;
  }
  const codeLine = (output as Record<string, unknown>).code_line;
  return typeof codeLine === "number" && codeLine > 0 ? codeLine : null;
}

/**
 * The line the code stopped on, taken from the failed recorded action. Actions
 * arrive newest-first, so the first failed one carrying a line is the one that
 * stopped the block.
 */
export function failingCodeLineFromActions(
  actions: Array<ActionsApiResponse> | null | undefined,
): number | null {
  const failingAction = (actions ?? []).find(
    (action) =>
      action.status === Status.Failed && actionCodeLine(action) !== null,
  );
  return failingAction ? actionCodeLine(failingAction) : null;
}

// unsupported_page_operation is one error code for six different guards, so the code alone
// cannot pick a remedy. codeblock/workflow.py puts the runner-authored class name on the failure
// output for exactly this; the names come from SAFE_DENIED_OPERATION_EXCEPTION_CLASSES, which
// allowlists them as carrying no page or parameter data.
const DENIAL_TEMPLATES: Record<string, CodeBlockFailureTemplate> = {
  "codeblock.page_operation_broker.PageOperationLimitExceeded":
    PAGE_OPERATION_LIMIT,
  "codeblock.page_operation_broker.HandleLimitExceeded": {
    kind: "limit",
    title: "The block held too many browser objects",
    guidance:
      "This block used more live browser objects in a single run than the per-run limit allows. Every query_selector or element_handle result, .all() on a filtered, get_by_* or frame-rooted locator, and each locator passed as an argument holds one object until it is released or the run ends. Fix with Ember can move the block to locator chains that hold none, release each object as it goes, or split the work across several runs.",
    recovery: "fix",
  },
  "codeblock.page_operation_broker.ArgumentLimitExceeded": {
    kind: "limit",
    title: "The block sent too much data to the page at once",
    guidance:
      "One browser operation in this block carried more data than a single call may send. Large data fits best as one text string, such as base64 or hex, rather than a list of values, and very large data has to go in smaller pieces. Fix with Ember can make that change.",
    recovery: "fix",
  },
  "codeblock.page_operation_broker.BlockedEgressError": {
    kind: "browser",
    title: "The block navigated to a blocked destination",
    guidance:
      "Navigation is limited to reachable external web addresses; internal, unroutable, and non-web destinations are refused. Fix with Ember can correct the URL this block navigates to.",
    recovery: "fix",
  },
};

function denialTemplate(
  output: WorkflowRunBlock["output"],
): { template: CodeBlockFailureTemplate; code: string } | null {
  if (!isRecord(output)) {
    return null;
  }
  const exceptionClass = output.runner_exception_class;
  if (typeof exceptionClass !== "string") {
    return null;
  }
  const template = DENIAL_TEMPLATES[exceptionClass];
  return template ? { template, code: exceptionClass } : null;
}

function templateFor(
  errorCodes: Array<string>,
  reason: string,
  output: WorkflowRunBlock["output"],
): { template: CodeBlockFailureTemplate; code: string | null } | null {
  const typedDeclaredError =
    isRecord(output) && Array.isArray(output.errors)
      ? output.errors.find(
          (error) =>
            isRecord(error) &&
            error.error_type === "USER_DEFINED_ERROR" &&
            typeof error.error_code === "string" &&
            errorCodes.includes(error.error_code),
        )
      : null;
  const typedDeclaredCode =
    isRecord(typedDeclaredError) &&
    typeof typedDeclaredError.error_code === "string"
      ? typedDeclaredError.error_code
      : null;
  // The backend's USER_DEFINED_ERROR discriminator is authoritative. The
  // second slot preserves older secure-runner rows, where the runner enum is
  // first and an accepted workflow code is appended without that discriminator.
  const [runnerCode, appendedDeclaredCode] = errorCodes;
  // The runner appends the browser's own net::ERR_ code in the same slot.
  const declaredCode =
    typedDeclaredCode ??
    (runnerCode &&
    runnerCode in FAILURE_TEMPLATES &&
    !appendedDeclaredCode?.startsWith("net::ERR_")
      ? appendedDeclaredCode
      : undefined);
  if (declaredCode) {
    return {
      code: declaredCode,
      template: {
        kind: "declared",
        title: `The workflow reported "${declaredCode}"`,
        guidance:
          "This code is declared in the workflow's error code mapping, so the block stopped deliberately. The reason below is the one the block reported.",
        recovery: "retry",
      },
    };
  }

  // Before the code lookup: a named guard is more specific than the code it reports under, and
  // the code lookup below returns early, so anything after it is unreachable for runner rows.
  const denial = denialTemplate(output);
  if (denial) {
    return { code: runnerCode ?? denial.code, template: denial.template };
  }

  if (
    runnerCode &&
    runnerCode !== "unspecified" &&
    runnerCode in FAILURE_TEMPLATES
  ) {
    return { code: runnerCode, template: FAILURE_TEMPLATES[runnerCode]! };
  }

  const reasonOnly = REASON_ONLY_FAILURES.find(({ pattern }) =>
    pattern.test(reason),
  );
  if (reasonOnly) {
    return { code: null, template: reasonOnly.template };
  }

  const matched = REASON_PATTERNS.find(({ pattern }) => pattern.test(reason));
  if (
    !runnerCode &&
    matched &&
    FAILURE_TEMPLATES[matched.code]?.recovery === "retry" &&
    exceptionName(reason)
  ) {
    return { code: null, template: FAILURE_TEMPLATES.user_code_error! };
  }
  if (matched) {
    return { code: matched.code, template: FAILURE_TEMPLATES[matched.code]! };
  }

  return runnerCode
    ? { code: runnerCode, template: FAILURE_TEMPLATES.unspecified! }
    : { code: null, template: FAILURE_TEMPLATES.unspecified! };
}

// Playwright words an operation that ran out of time as "Timeout <ms>ms exceeded", on both engines, prefixed
// "<Class>.<method>: " only for calls through its API wrapper (its own waiters and Skyvern's typing interception
// raise it bare). The generic browser and time-limit templates misattribute it: the block still had time left.
const PLAYWRIGHT_TIMEOUT =
  /(?:\b[A-Z][A-Za-z]*\.([a-z_]+): )?Timeout (\d+)ms exceeded/;
const PAGE_LOAD_METHODS = new Set(["goto", "reload", "go_back", "go_forward"]);
const CLICK_METHODS = new Set([
  "click",
  "dblclick",
  "tap",
  "check",
  "uncheck",
  "set_checked",
]);
const INPUT_METHODS = new Set([
  "fill",
  "type",
  "press",
  "press_sequentially",
  "select_option",
  "set_input_files",
  "clear",
]);

function formatTimeoutDuration(ms: number): string {
  if (ms < 1000) {
    return `${ms} ${ms === 1 ? "millisecond" : "milliseconds"}`;
  }
  const seconds = Math.round(ms / 100) / 10;
  return `${seconds} ${seconds === 1 ? "second" : "seconds"}`;
}

function playwrightTimeoutTemplate(
  text: string,
): CodeBlockFailureTemplate | null {
  const match = text.match(PLAYWRIGHT_TIMEOUT);
  if (!match?.[2]) {
    return null;
  }
  const method = match[1] ?? "";
  const duration = formatTimeoutDuration(Number.parseInt(match[2], 10));
  if (PAGE_LOAD_METHODS.has(method)) {
    return {
      kind: "browser",
      title: `A page took more than ${duration} to load`,
      guidance:
        "The site was slow to finish loading, so the code stopped waiting for it. Retry if the site was having a slow moment. If it keeps happening, Fix with Ember can wait only for the element the next step needs instead of the whole page. If the block works through many pages in one go, Fix with Ember can also process them in smaller batches so each part finishes well within the code block time limit.",
      recovery: "either",
    };
  }
  if (CLICK_METHODS.has(method)) {
    return {
      kind: "browser",
      title: `A click on the page did not go through within ${duration}`,
      guidance:
        "The element may not have appeared yet, or something else on the page, such as a pop-up or overlay, was covering it. Check this block's screenshot. Retry if the site was slow; if it keeps happening, Fix with Ember can wait for the element or close what is in the way.",
      recovery: "either",
    };
  }
  if (INPUT_METHODS.has(method)) {
    return {
      kind: "browser",
      title: `Filling in a field on the page did not finish within ${duration}`,
      guidance:
        "The field may not have appeared yet, or it was covered or disabled. Check this block's screenshot. Retry if the site was slow; if it keeps happening, Fix with Ember can wait for the field or update the step if the page changed.",
      recovery: "either",
    };
  }
  return {
    kind: "browser",
    title: `A browser operation did not finish within ${duration}`,
    guidance:
      "The page did not reach the state the code was waiting for in time. Check this block's screenshot. Retry if the site was slow; if the page changed, Fix with Ember can update the step.",
    recovery: "either",
  };
}

/**
 * Classify a failed code block into the error state the UI presents: a plain
 * headline, one actionable next step, and which recovery affordances make sense.
 * Returns null for anything that is not a failed code block.
 */
export function describeCodeBlockFailure(
  block: Pick<
    WorkflowRunBlock,
    "block_type" | "failure_reason" | "error_codes" | "actions" | "output"
  >,
): CodeBlockFailure | null {
  if (block.block_type !== "code") {
    return null;
  }
  const reason = block.failure_reason?.trim() ?? "";
  const errorCodes = (block.error_codes ?? []).filter(
    (code) => typeof code === "string" && code.length > 0,
  );
  if (!reason && errorCodes.length === 0) {
    return null;
  }

  const resolved = templateFor(errorCodes, reason, block.output);
  if (!resolved) {
    return null;
  }
  const facts = codeFailureFacts(block.output);
  const { code } = resolved;
  // A runner-stamped `timeout` is the block's own time limit, so only a reason-only `timeout` (the
  // inline engine's TimeoutError) may be an operation timeout. A declared error keeps its heading, and
  // the AI fallback's own reason, appended after the code's, never describes the code block.
  const operationTimeout =
    resolved.template.kind !== "declared" &&
    (code === "browser_operation_failed" ||
      (code === "timeout" && !errorCodes.includes("timeout")))
      ? playwrightTimeoutTemplate(
          `${facts.message ?? ""}\n${reason.split("\nAI fallback:")[0]}`,
        )
      : null;
  const template = operationTimeout ?? resolved.template;
  const line =
    facts.line ??
    lineFromReason(reason) ??
    failingCodeLineFromActions(block.actions);

  return {
    ...template,
    // Only an allowlisted builtin raise carries the author's own sentence; runner refusals and
    // class-less inline text are platform or driver text, so they keep the template title.
    title:
      template.kind === "user-code" && facts.exceptionClass && facts.message
        ? facts.message
        : template.title,
    code,
    line,
    message: facts.message,
    exceptionClass:
      facts.exceptionClass ??
      (template.kind === "user-code" ? exceptionName(reason) : null),
    sourceLine: facts.sourceLine,
    tunnelFailed: errorCodes.includes("net::ERR_TUNNEL_CONNECTION_FAILED"),
  };
}

/**
 * The code block behind a run's failure, if one is. The run reason is the block
 * reason wrapped by each enclosing block ("code block failed. failure reason:
 * …"), so containment ties the two together. Continued failures cannot end the
 * run, and a later finally failure is only the culprit when no body block
 * matches.
 */
export function findRunCodeBlockFailure(
  runFailureReason: string | null | undefined,
  timeline: Array<WorkflowRunTimelineItem> | null | undefined,
  finallyBlockLabel?: string | null,
): RunCodeBlockFailure | null {
  const runReason = runFailureReason?.trim();
  if (!runReason || !timeline) {
    return null;
  }
  const findCulprit = (
    items: Array<WorkflowRunTimelineItem>,
    includeFinally: boolean,
  ): WorkflowRunBlock | null => {
    for (const item of items) {
      if (
        isBlockItem(item) &&
        item.block.block_type === "code" &&
        !item.block.continue_on_failure &&
        (includeFinally || item.block.label !== finallyBlockLabel) &&
        item.block.failure_reason &&
        runReason.includes(item.block.failure_reason.trim())
      ) {
        return item.block;
      }
      const childCulprit = findCulprit(item.children, includeFinally);
      if (childCulprit) {
        return childCulprit;
      }
    }
    return null;
  };
  const culprit = findCulprit(timeline, false) ?? findCulprit(timeline, true);
  if (culprit === null) {
    return null;
  }
  const failure = describeCodeBlockFailure(culprit);
  return failure === null
    ? null
    : { ...failure, workflowRunBlockId: culprit.workflow_run_block_id };
}

export function formatCodeBlockErrorCode(code: string): string {
  return Object.prototype.hasOwnProperty.call(FAILURE_TEMPLATES, code)
    ? FAILURE_TEMPLATES[code]!.title
    : code;
}
