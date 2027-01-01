import { stableStringify } from "@/util/stableStringify";
import { WorkflowBlock } from "../types/workflowTypes";

// Backend-generated fields that diverge across workflow versions even when the
// user-visible block content is unchanged. Ember's rehydrated proposal
// regenerates IDs and timestamps for every parameter, and convert_workflow_definition
// rebuilds BranchCondition with a fresh UUID `id`, so leaving any of these in
// the equality input would flip every block to "modified". The bare `id` here
// targets BranchCondition.id - the only non-suffixed ID field in the block
// model today; revisit if a block type ever gains a user-meaningful `id`.
const COMPARISON_OMIT_KEYS = new Set([
  "output_parameter",
  "workflow_id",
  "created_at",
  "modified_at",
  "deleted_at",
  "id",
]);

// Not block content: the label is the block's identity, `next_block_label`
// follows from where the block sits, and loop children are compared as blocks
// of their own.
const STRUCTURAL_BLOCK_KEYS: ReadonlySet<string> = new Set([
  "label",
  "next_block_label",
  "loop_blocks",
]);

const BASE_BLOCK_DEFAULTS: Record<string, unknown> = {
  continue_on_failure: false,
  disable_cache: false,
  ignore_workflow_system_prompt: false,
  next_loop_on_failure: false,
};

const TASK_BLOCK_TYPES = new Set([
  "task",
  "validation",
  "human_interaction",
  "action",
  "navigation",
  "extraction",
  "login",
  "file_download",
  "goto_url",
]);

const TASK_BLOCK_DEFAULTS: Record<string, unknown> = {
  title: "",
  task_type: "general",
  max_retries: 0,
  complete_criterion_is_untrusted: false,
  complete_on_download: false,
  complete_verification: true,
  include_action_history_in_verification: false,
  include_extracted_text: true,
};

// Mirrors the backend block models and the per-type values workflow_definition_converter.py sets.
const BLOCK_TYPE_DEFAULTS: Record<string, Record<string, unknown>> = {
  action: {
    task_type: "action",
    max_steps_per_run: 1,
    complete_verification: false,
  },
  agent_step: { allow_open_destinations_after_private_read: false },
  computer_use: { ...TASK_BLOCK_DEFAULTS, engine: "anthropic-cua" },
  email_inbox: {
    received_since_run_start: false,
    skip_known_senders: false,
    trigger_email: false,
    unread_only: false,
  },
  extraction: { include_extracted_text: false, complete_verification: false },
  file_download: {
    download_target: "website",
    complete_on_download: true,
    complete_verification: true,
    continue_on_empty: false,
    include_action_history_in_verification: true,
  },
  file_upload: { continue_on_empty: false },
  for_loop: { complete_if_empty: false },
  goto_url: { engine: "skyvern-1.0", complete_verification: false },
  human_interaction: { engine: "skyvern-1.0" },
  send_email: { cc: [], bcc: [], credential_source: "native" },
  task_v2: { max_iterations: 50 },
  validation: {
    task_type: "validation",
    max_steps_per_run: 2,
    without_page_information: false,
  },
};

/** The value the server gives a step's setting when it is left out, for the settings where that is not null. */
function blockFieldDefaults(blockType: unknown): Record<string, unknown> {
  if (typeof blockType !== "string") return BASE_BLOCK_DEFAULTS;
  return {
    ...BASE_BLOCK_DEFAULTS,
    ...(TASK_BLOCK_TYPES.has(blockType) ? TASK_BLOCK_DEFAULTS : {}),
    ...BLOCK_TYPE_DEFAULTS[blockType],
  };
}

function shouldOmitForComparison(key: string): boolean {
  return COMPARISON_OMIT_KEYS.has(key) || key.endsWith("_parameter_id");
}

type RawFieldChange = {
  key: string;
  before: unknown;
  after: unknown;
};

function isEmptyValue(value: unknown): boolean {
  if (value === null || value === undefined || value === "") return true;
  if (Array.isArray(value)) return value.length === 0;
  if (typeof value === "object") return Object.keys(value).length === 0;
  return false;
}

function comparableValue(value: unknown): string | undefined {
  // Absent, null, and empty all read as "not set" to a reviewer, and the two
  // sides reach the panel through different serializers that disagree on them.
  if (isEmptyValue(value)) return undefined;
  return stableStringify(value, { omit: shouldOmitForComparison });
}

function areValuesEquivalent(before: unknown, after: unknown): boolean {
  return comparableValue(before) === comparableValue(after);
}

function diffRecordFields(
  before: Record<string, unknown>,
  after: Record<string, unknown>,
  ignoredKeys: ReadonlySet<string> = new Set(),
): Array<RawFieldChange> {
  const keys = [...new Set([...Object.keys(after), ...Object.keys(before)])];
  return keys
    .filter((key) => !ignoredKeys.has(key) && !shouldOmitForComparison(key))
    .filter((key) => !areValuesEquivalent(before[key], after[key]))
    .map((key) => ({ key, before: before[key], after: after[key] }));
}

// A block's parameters embed whole inputs, which are reviewed on their own, so
// a block only differs in which inputs it reads. Branch targets are structure,
// like `next_block_label`.
function comparableBlock(block: WorkflowBlock): Record<string, unknown> {
  const record = { ...block } as Record<string, unknown>;
  // Server model dumps include schema defaults that canvas save data can omit.
  const defaults = blockFieldDefaults(record.block_type);
  Object.entries(defaults).forEach(([key, value]) => {
    if (record[key] === null || record[key] === undefined) {
      record[key] = value;
    }
  });
  if (Array.isArray(record.parameters)) {
    record.parameters = record.parameters.map((parameter: unknown) =>
      parameter !== null &&
      typeof parameter === "object" &&
      typeof (parameter as { key?: unknown }).key === "string"
        ? (parameter as { key: string }).key
        : parameter,
    );
  }
  if (Array.isArray(record.branch_conditions)) {
    record.branch_conditions = record.branch_conditions.map(
      (branch: Record<string, unknown>) => ({
        ...branch,
        next_block_label: undefined,
      }),
    );
  }
  return record;
}

function diffBlockFields(
  before: WorkflowBlock,
  after: WorkflowBlock,
): Array<RawFieldChange> {
  return diffRecordFields(
    comparableBlock(before),
    comparableBlock(after),
    STRUCTURAL_BLOCK_KEYS,
  );
}

export {
  areValuesEquivalent,
  blockFieldDefaults,
  diffBlockFields,
  diffRecordFields,
  isEmptyValue,
  shouldOmitForComparison,
  type RawFieldChange,
};
