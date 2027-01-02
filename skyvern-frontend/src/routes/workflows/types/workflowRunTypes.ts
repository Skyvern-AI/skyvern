import { ActionsApiResponse, RunEngine, Status } from "@/api/types";
import {
  isTaskVariantBlock,
  WorkflowBlock,
  WorkflowBlockType,
  WorkflowBlockTypes,
} from "./workflowTypes";
import { ActionItem } from "../workflowRun/WorkflowRunOverview";

export const WorkflowRunTimelineItemTypes = {
  Thought: "thought",
  Block: "block",
} as const;

export type WorkflowRunTimelineItemType =
  (typeof WorkflowRunTimelineItemTypes)[keyof typeof WorkflowRunTimelineItemTypes];

export type ObserverThought = {
  thought_id: string;
  user_input: string | null;
  observation: string | null;
  thought: string | null;
  answer: string | null;
  created_at: string;
  modified_at: string;
};

export type WorkflowRunBlock = {
  attempt_number?: number | null;
  workflow_run_block_id: string;
  workflow_run_id: string;
  parent_workflow_run_block_id: string | null;
  block_type: WorkflowBlockType;
  label: string | null;
  description: string | null;
  title: string | null;
  status: Status | null;
  failure_reason: string | null;
  finish_reason?: string | null;
  error_codes?: Array<string> | null;
  output: object | Array<unknown> | string | null;
  continue_on_failure: boolean;
  task_id: string | null;
  url: string | null;
  final_url?: string | null;
  navigation_goal: string | null;
  navigation_payload: Record<string, unknown> | null;
  data_extraction_goal: string | null;
  data_schema: object | Array<unknown> | string | null;
  terminate_criterion: string | null;
  complete_criterion: string | null;
  include_action_history_in_verification: boolean | null;
  engine: RunEngine | null;
  actions: Array<ActionsApiResponse> | null;
  recipients?: Array<string> | null;
  attachments?: Array<string> | null;
  subject?: string | null;
  body?: string | null;
  prompt?: string | null;
  wait_sec?: number | null;
  method?: string | null;
  headers?: Record<string, string> | null;
  request_body?: Record<string, unknown> | Array<unknown> | string | null;
  executed_branch_id?: string | null;
  executed_branch_expression?: string | null;
  executed_branch_result?: boolean | null;
  executed_branch_next_block?: string | null;
  created_at: string;
  modified_at: string;
  duration: number | null;

  // for loop block itself
  loop_values: Array<unknown> | null;

  // for blocks in loop
  current_value: string | null;
  current_index: number | null;

  // human interaction block
  instructions?: string | null;
  positive_descriptor?: string | null;
  negative_descriptor?: string | null;

  // agent step block: its calls in run order, the last one possibly still running
  tool_calls?: Array<AgentStepToolCall> | null;

  // by action_id
  action_details?: Record<
    string,
    Pick<
      ActionsApiResponse,
      | "opened_site"
      | "pressed_key"
      | "wait_seconds"
      | "file_name"
      | "target"
      | "sent_form"
    >
  > | null;
};

export type AgentStepToolCall = {
  index: number;
  tool: string;
  status?: Status | "invalid_arguments" | null;
  started_at: string;
  finished_at?: string | null;
  arguments: string;
  block_type?: WorkflowBlockType | null;
  label?: string | null;
  // The child block's workflow YAML block, as JSON.
  block?: string | null;
  child_workflow_run_block_id?: string | null;
};

export function isWorkflowRunLoopContainerBlock(block: {
  block_type: WorkflowBlockType;
}): boolean {
  return block.block_type === "for_loop" || block.block_type === "while_loop";
}

export type WorkflowRunTimelineBlockItem = {
  attempt?: number;
  type: "block";
  block: WorkflowRunBlock;
  // Set on the first row that replaced a task_v2 block: the replaced blocks' own rows, innermost first.
  task_v2_blocks?: Array<WorkflowRunBlock> | null;
  children: Array<WorkflowRunTimelineItem>;
  thought: null;
  created_at: string;
  modified_at: string;
};

export type WorkflowRunTimelineThoughtItem = {
  attempt?: number;
  type: "thought";
  block: null;
  children: Array<WorkflowRunTimelineItem>;
  thought: ObserverThought;
  created_at: string;
  modified_at: string;
};

export type WorkflowRunTimelineItem =
  | WorkflowRunTimelineBlockItem
  | WorkflowRunTimelineThoughtItem;

export function isThoughtItem(
  item: unknown,
): item is WorkflowRunTimelineThoughtItem {
  return (
    typeof item === "object" &&
    item !== null &&
    "type" in item &&
    item.type === "thought" &&
    "thought" in item &&
    item.thought !== null
  );
}

export function isBlockItem(
  item: unknown,
): item is WorkflowRunTimelineBlockItem {
  return (
    typeof item === "object" &&
    item !== null &&
    "type" in item &&
    item.type === "block" &&
    "block" in item &&
    item.block !== null
  );
}

export function countActionsInTimeline(
  timelineItems: Array<WorkflowRunTimelineItem>,
): number {
  return timelineItems.reduce((total, item) => {
    let count = 0;
    if (isBlockItem(item)) {
      // Workflow-run blocks can carry backend-generated actions outside the
      // editor's task-variant taxonomy, e.g. conditional extraction actions.
      // Count the API surface directly so the timeline header matches what
      // users can expand and inspect in the run detail panel.
      count += item.block?.actions?.length ?? 0;
    }
    if (item.children.length > 0) {
      count += countActionsInTimeline(item.children);
    }
    return total + count;
  }, 0);
}

export function countCompletedTopLevelBlocks(
  timelineItems: Array<WorkflowRunTimelineItem>,
): number {
  return timelineItems.reduce((total, item) => {
    if (
      isBlockItem(item) &&
      (item.block.status === Status.Completed ||
        item.block.status === Status.Skipped)
    ) {
      return total + 1;
    }
    return total;
  }, 0);
}

export function findUnexecutedDefinedBlocks(
  definedBlocks: Array<WorkflowBlock>,
  timelineItems: Array<WorkflowRunTimelineItem>,
): Array<WorkflowBlock> {
  // Walk the whole tree: defined blocks executed inside a conditional's
  // branch appear as nested children, not roots, and must not be reported
  // as unexecuted.
  const executedLabels = new Set<string>();
  const stack = [...timelineItems];
  while (stack.length > 0) {
    const item = stack.pop()!;
    if (isBlockItem(item) && item.block.label !== null) {
      executedLabels.add(item.block.label);
    }
    stack.push(...item.children);
  }
  return definedBlocks.filter((block) => !executedLabels.has(block.label));
}

export function isWorkflowRunBlock(item: unknown): item is WorkflowRunBlock {
  return (
    typeof item === "object" &&
    item !== null &&
    "block_type" in item &&
    "workflow_run_block_id" in item
  );
}

export function isObserverThought(item: unknown): item is ObserverThought {
  return (
    typeof item === "object" &&
    item !== null &&
    "thought_id" in item &&
    "thought" in item
  );
}

export function isAction(item: unknown): item is ActionsApiResponse {
  return typeof item === "object" && item !== null && "action_id" in item;
}

export function isActionItem(item: unknown): item is ActionItem {
  return (
    typeof item === "object" &&
    item !== null &&
    "block" in item &&
    isWorkflowRunBlock(item.block) &&
    "action" in item &&
    isAction(item.action)
  );
}

export function hasExtractedInformation(
  item: unknown,
): item is { extracted_information: unknown } {
  return (
    item !== null && typeof item === "object" && "extracted_information" in item
  );
}

export function hasNavigationGoal(
  item: unknown,
): item is { navigation_goal: unknown } {
  return item !== null && typeof item === "object" && "navigation_goal" in item;
}

type BlockExtractionDisplayFields = {
  block_type: WorkflowBlockType;
  status: Status | null;
  output: unknown;
};

export function shouldShowExtractedInformation(
  block: BlockExtractionDisplayFields,
): boolean {
  if (block.status !== Status.Completed) {
    return false;
  }
  if (!hasExtractedInformation(block.output)) {
    return false;
  }
  return (
    isTaskVariantBlock(block) || block.block_type === WorkflowBlockTypes.Code
  );
}

export function getExtractedInformationDisplayValue(
  block: BlockExtractionDisplayFields,
): unknown {
  if (!hasExtractedInformation(block.output)) {
    return null;
  }
  return block.output.extracted_information ?? null;
}

// Branch evaluation types for conditional blocks
export type BranchEvaluation = {
  branch_id: string;
  branch_index: number;
  criteria_type: "jinja2_template" | "prompt" | null;
  original_expression: string | null;
  // The backend drops this key on every branch that did not match.
  rendered_expression?: string | null;
  result: boolean | null;
  is_matched: boolean;
  is_default: boolean;
  next_block_label: string | null;
  error: string | null;
};

export type ConditionalBlockOutput = {
  evaluations?: Array<BranchEvaluation>;
  matched_branch_index?: number | null;
  evaluation_error?: string | null;
};

export function hasEvaluations(
  output: unknown,
): output is ConditionalBlockOutput {
  return (
    output !== null &&
    typeof output === "object" &&
    "evaluations" in output &&
    Array.isArray((output as ConditionalBlockOutput).evaluations)
  );
}

const SEND_TRANSPORTS = ["gmail", "outlook", "smtp"] as const;
const SEND_OUTCOMES = ["accepted", "failed", "unknown"] as const;

export type SendEmailOutput = {
  transport: (typeof SEND_TRANSPORTS)[number];
  outcome: (typeof SEND_OUTCOMES)[number];
  replayed: boolean;
  to: string[];
  cc: string[];
  bcc: string[];
  subject: string | null;
  attachments: string[];
};

function stringList(value: unknown): string[] {
  return Array.isArray(value)
    ? value.filter((item): item is string => typeof item === "string")
    : [];
}

export function readSendEmailOutput(output: unknown): SendEmailOutput | null {
  if (typeof output !== "object" || output === null) {
    return null;
  }
  const candidate = output as Record<string, unknown>;
  const transport = SEND_TRANSPORTS.find((t) => t === candidate.transport);
  const outcome = SEND_OUTCOMES.find((o) => o === candidate.outcome);
  if (!transport || !outcome) {
    return null;
  }
  return {
    transport,
    outcome,
    replayed: candidate.replayed === true,
    to: stringList(candidate.to),
    cc: stringList(candidate.cc),
    bcc: stringList(candidate.bcc),
    subject: typeof candidate.subject === "string" ? candidate.subject : null,
    attachments: stringList(candidate.attachments),
  };
}

const acceptedTitles: Record<SendEmailOutput["transport"], string> = {
  gmail: "Gmail accepted the message",
  outlook: "Outlook accepted the message",
  smtp: "The mail server accepted the message",
};

export function sendEmailOutcomeSummary(output: SendEmailOutput): string {
  const title =
    output.outcome === "accepted"
      ? acceptedTitles[output.transport]
      : output.outcome === "failed"
        ? "Not sent"
        : "Outcome unknown";
  return output.replayed ? `${title} (not sent again)` : title;
}
