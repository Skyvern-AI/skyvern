import type { FailureCategory, MailboxProvider } from "@/api/types";

// Mirrors FailureCategory in skyvern/forge/failure_classifier.py. Workflow authors can also raise
// their own free-form error codes as the category; those are shown verbatim because customers match
// on the exact code, with the author's description (carried in `reasoning`) as the explanation.
type FailureCategoryDisplay = {
  label: string;
  description: string;
};

const FAILURE_CATEGORY_DISPLAY = {
  ANTI_BOT_DETECTION: {
    label: "Blocked by bot protection",
    description:
      "The site showed a CAPTCHA or bot check that the run couldn't get past.",
  },
  PROXY_ERROR: {
    label: "Proxy connection failed",
    description:
      "The run couldn't connect through its proxy. Retry, or set another Proxy Location.",
  },
  BROWSER_ERROR: {
    label: "Browser error",
    description:
      "The browser crashed, stopped responding, or closed the page unexpectedly. Retrying usually helps, because a new run gets a fresh browser. If the run uses a browser session or connects to your own browser, start a new session or restart that browser first.",
  },
  BROWSER_SESSION_EXPIRED: {
    label: "Browser session expired",
    description:
      "The browser session this run was sent to had already reached its time limit, so the run never started. Running it again with the same browser session will fail the same way. Create a new browser session and run again, or leave the browser session empty to start a fresh browser.",
  },
  NAVIGATION_FAILURE: {
    label: "Couldn't open the page",
    description:
      "The page didn't load or redirected somewhere unexpected, such as a 404. Check the failure reason and the URL.",
  },
  PAGE_LOAD_TIMEOUT: {
    label: "Page load timed out",
    description:
      "The page didn't finish loading in time. Check the URL, or retry if the site is slow.",
  },
  ELEMENT_STATE_TIMEOUT: {
    label: "Element never became ready",
    description:
      "An element on the page didn't become visible or clickable in time.",
  },
  AUTH_FAILURE: {
    label: "Login failed",
    description:
      "The run couldn't sign in to the site, for example because the login or a 2FA step was rejected.",
  },
  LLM_ERROR: {
    label: "AI model error",
    description:
      "The AI model running this task returned an error or didn't respond. This is usually temporary, so retry the run.",
  },
  CREDENTIAL_ERROR: {
    label: "Credential problem",
    description:
      "The credentials for this run are missing or couldn't be used. Check the credentials it uses.",
  },
  DATA_EXTRACTION_FAILURE: {
    label: "Couldn't extract data",
    description:
      "The run couldn't read or extract the requested data from the page. Check that the page loaded correctly and, if extracting, the goal and schema.",
  },
  ELEMENT_NOT_FOUND: {
    label: "Element not found",
    description: "The run couldn't find the element it needed on the page.",
  },
  WRONG_PAGE_STATE: {
    label: "Unexpected page",
    description:
      "The site showed a different page or state than the run expected.",
  },
  MAX_STEPS_EXCEEDED: {
    label: "Step limit reached",
    description:
      "The run used its maximum number of steps before finishing. Raise the step limit or simplify the goal.",
  },
  // Task V3 run caps: steps, turns, tool calls, tokens, or wall-clock time.
  BUDGET_EXHAUSTED: {
    label: "Step or time limit reached",
    description:
      "The run hit its step or time limit before finishing. This isn't a billing or credits issue. Raise the step limit or simplify the goal.",
  },
  LLM_REASONING_ERROR: {
    label: "AI chose the wrong action",
    description:
      "The AI misread the page or took the wrong action. A more specific goal often helps.",
  },
  INFRASTRUCTURE_ERROR: {
    label: "Temporary system error",
    description:
      "Something went wrong on Skyvern's side, such as a network or capacity problem. Retrying usually helps.",
  },
  WEBSITE_ERROR: {
    label: "Website error",
    description:
      "The website had a problem on its side, such as a 502 Bad Gateway, an outage, or maintenance. Nothing is wrong with your workflow. Retrying later usually helps.",
  },
  PARAMETER_BINDING_ERROR: {
    label: "Parameter setup failed",
    description:
      "An internal setup step for this run's parameters failed. Retry, or contact support if it persists.",
  },
  CODE_BLOCK_ERROR: {
    label: "Code block error",
    description:
      "Open the run to see the error and the line, then fix the block's code. Running it again unchanged will usually fail the same way.",
  },
  BUSINESS_OUTCOME: {
    label: "Stopped for a business reason",
    description:
      "The run stopped because of a real condition on the site or in its inputs, such as a record that doesn't exist or a closed posting. Check the failure reason and the run's inputs.",
  },
  UNKNOWN: {
    label: "Unknown failure",
    description:
      "Skyvern couldn't determine the cause. See the failure reason for details.",
  },
} satisfies Record<string, FailureCategoryDisplay>;

type KnownFailureCategory = keyof typeof FAILURE_CATEGORY_DISPLAY;

function isKnownFailureCategory(
  category: string,
): category is KnownFailureCategory {
  return Object.prototype.hasOwnProperty.call(
    FAILURE_CATEGORY_DISPLAY,
    category,
  );
}

function getFailureCategoryDisplay({
  category,
  reasoning,
}: Pick<FailureCategory, "category" | "reasoning">): FailureCategoryDisplay {
  if (isKnownFailureCategory(category)) {
    return FAILURE_CATEGORY_DISPLAY[category];
  }
  return {
    label: category,
    description:
      (typeof reasoning === "string" && reasoning.trim()) ||
      "See the failure reason for details.",
  };
}

const HAR_ANTI_BOT_DIAGNOSTIC = "har_anti_bot_diagnostic";
const MODEL_VERDICT = "model_verdict";

function lostMailboxProvider(reasonCode: unknown): MailboxProvider | null {
  if (reasonCode === "gmail_needs_reconnect") return "gmail";
  if (reasonCode === "outlook_needs_reconnect") return "outlook";
  return null;
}

// failure_category is untyped JSON on the backend and can carry model output, so guard at runtime.
// A HAR diagnostic, a Task V3 model verdict or a lost inbox in first place is not a category of its own.
function getPrimaryFailureCategory(
  entries: ReadonlyArray<FailureCategory> | null | undefined,
): FailureCategory | null {
  const first = Array.isArray(entries) ? entries[0] : undefined;
  if (
    !first ||
    first.reason_code === HAR_ANTI_BOT_DIAGNOSTIC ||
    first.reason_code === MODEL_VERDICT ||
    lostMailboxProvider(first.reason_code) ||
    typeof first.category !== "string" ||
    !first.category.trim()
  ) {
    return null;
  }
  return first;
}

/** The mail service of the lost inbox that a failed login's code goes to, null without one. */
function lostMailbox(
  entries: ReadonlyArray<FailureCategory> | null | undefined,
): MailboxProvider | null {
  if (!Array.isArray(entries)) return null;
  for (const entry of entries) {
    const provider = lostMailboxProvider(entry?.reason_code);
    if (provider) return provider;
  }
  return null;
}

export {
  getFailureCategoryDisplay,
  getPrimaryFailureCategory,
  HAR_ANTI_BOT_DIAGNOSTIC,
  lostMailbox,
};
