import { WorkflowParameterValueType } from "../workflows/types/workflowTypes";

type TemplateCategory = "gov" | "lookup" | "finance" | "purchasing" | "forms";

const TEMPLATE_CATEGORIES: Record<
  TemplateCategory,
  { label: string; filterLabel: string; stage: string; ink: string }
> = {
  gov: {
    label: "Government form",
    filterLabel: "Government forms",
    stage: "bg-indigo-50 dark:bg-indigo-400/15",
    ink: "text-indigo-700 dark:text-indigo-300",
  },
  lookup: {
    label: "Lookup",
    filterLabel: "Lookups",
    stage: "bg-teal-50 dark:bg-teal-400/15",
    ink: "text-teal-700 dark:text-teal-300",
  },
  finance: {
    label: "Finance",
    filterLabel: "Finance",
    stage: "bg-amber-50 dark:bg-amber-400/15",
    ink: "text-amber-800 dark:text-amber-300",
  },
  purchasing: {
    label: "Purchasing",
    filterLabel: "Purchasing",
    stage: "bg-rose-50 dark:bg-rose-400/15",
    ink: "text-rose-700 dark:text-rose-300",
  },
  forms: {
    label: "Form",
    filterLabel: "Forms",
    stage: "bg-sky-50 dark:bg-sky-400/15",
    ink: "text-sky-700 dark:text-sky-300",
  },
};

const CATEGORY_ORDER: Array<TemplateCategory> = [
  "gov",
  "lookup",
  "finance",
  "purchasing",
  "forms",
];

// The six that stand first, in this order: the most used one, then five that gave a right result with their own
// example (December 2026). Each entry lists the same template's ids across production and staging.
const FIRST_TEMPLATE_IDS: ReadonlyArray<ReadonlyArray<string>> = [
  ["wpid_462707285715519276", "wpid_369161749055928862"], // Download invoices
  ["wpid_611439749735000802"], // Fill out a form
  ["wpid_611440019722553702"], // Collect product prices
  ["wpid_459013964273286908"], // Look up a company
  ["wpid_459004755863403666"], // Look up a person
  ["wpid_357290139535158898"], // Fill a shopping cart
];

const SAMPLE_MEMBER = { member_id: "SH-20458", birth_date: "07/19/1984" };

// Nobody can read what a Redacted input of ours holds, so its made-up example stands here.
const REDACTED_EXAMPLES: Readonly<
  Record<string, Readonly<Record<string, string | string[]>>>
> = {
  // Check many licenses
  wpid_614279825643241762: {
    licenses: [
      "Morgan Cloudhollow, S-20773, 02/17/1991",
      "Robin Windleheath, N-24508, 09/30/1979",
      "Casey Honeyfen, T-30894, 11/05/1999",
      "Dana Brightgrove, N-20417, 03/14/1988",
      "Rowan Juniperbell, A-11830, 07/22/1985",
    ],
  },
  wpid_614300810853449952: { member: "Maria Ortega" }, // Check eligibility
  // List unpaid claims
  wpid_614658385065933532: {
    account_numbers: [
      "BAT-31206",
      "BAT-31219",
      "BAT-31224",
      "BAT-31240",
      "BAT-31251",
    ],
  },
  wpid_614817876703978546: { member_id: "KM-48213-02" }, // Count hours left
  wpid_614818065682540260: SAMPLE_MEMBER, // Get dental benefits
  wpid_614817988373128672: SAMPLE_MEMBER, // Find other insurance
};

function categorizeTemplate(title: string): TemplateCategory | null {
  if (/\b(invoices?|bills?)\b/i.test(title)) return "finance";
  if (/\b(purchas\w*|checkout|orders?|cart|prices?)\b/i.test(title))
    return "purchasing";
  if (/\b(look\s?-?up|search|verif\w*)\b/i.test(title)) return "lookup";
  if (
    /\b(filings?|registration|annual report|renewal|form DE 1|statement of information)\b/i.test(
      title,
    )
  )
    return "gov";
  if (/\b(application|contact|forms?)\b/i.test(title)) return "forms";
  if (
    /^(check|find|watch|screen|catch|collect|compare|count|download|get|list|read|review|track)\b/i.test(
      title,
    )
  )
    return "lookup";
  if (/^(add|ask|book|file|make|move|renew)\b/i.test(title)) return "forms";
  return null;
}

/** Splits "Agency - Task" titles so the task can lead the card. */
function splitTemplateTitle(title: string): {
  name: string;
  publisher: string | null;
} {
  const match = /\s[-–—]\s/.exec(title);
  if (!match) return { name: title, publisher: null };
  const publisher = title.slice(0, match.index).trim();
  const name = title.slice(match.index + match[0].length).trim();
  if (!name || !publisher) return { name: title, publisher: null };
  return { name, publisher };
}

function firstSentence(text: string): string {
  return /^[\s\S]+?[.!?](?=\s+[^\sa-z]|\s*$)/.exec(text)?.[0] ?? text;
}

function templateRank(workflowPermanentId: string): number {
  const rank = FIRST_TEMPLATE_IDS.findIndex((ids) =>
    ids.includes(workflowPermanentId),
  );
  return rank === -1 ? FIRST_TEMPLATE_IDS.length : rank;
}

/** Only if it fits the type that the input has now: a text input would send a list as one text. */
function redactedExample(
  workflowPermanentId: string | undefined,
  key: string,
  type: string | undefined,
): string | string[] | undefined {
  const example = REDACTED_EXAMPLES[workflowPermanentId ?? ""]?.[key];
  const fits = Array.isArray(example)
    ? WorkflowParameterValueType.JSON
    : WorkflowParameterValueType.String;
  return type === fits ? example : undefined;
}

/** Whether a Redacted input with this name takes a list. A copy of our agent has the input, but not the example. */
function takesList(key: string): boolean {
  return Object.values(REDACTED_EXAMPLES).some((examples) =>
    Array.isArray(examples[key]),
  );
}

export {
  CATEGORY_ORDER,
  TEMPLATE_CATEGORIES,
  categorizeTemplate,
  firstSentence,
  redactedExample,
  splitTemplateTitle,
  takesList,
  templateRank,
};
export type { TemplateCategory };
