import type { Node } from "@xyflow/react";
import { NodeBaseData } from "../types";
import {
  debuggableWorkflowBlockTypes,
  type CodeBlockStep,
} from "@/routes/workflows/types/workflowTypes";

export type CodeBlockNodeData = NodeBaseData & {
  code: string;
  parameterKeys: Array<string> | null;
  errorCodeMapping: string;
  prompt: string | null;
  steps: Array<CodeBlockStep> | null;
  dataSchema: string;
  userOwnedGoal: boolean | null;
  goalNeedsRegeneration: boolean | null;
  codeEditedByHand: boolean | null;
  totpVerificationUrl: string | null;
  // Editor-only: the Goal as it was before the person began editing it, so Undo can restore it and a
  // first Goal can be told from a changed one. Never saved.
  goalBeforeEdit?: GoalBeforeEdit | null;
};

export type GoalBeforeEdit = {
  prompt: string | null;
  userOwnedGoal: boolean | null;
  goalNeedsRegeneration: boolean | null;
  codeEditedByHand: boolean | null;
};

export type CodeBlockNode = Node<CodeBlockNodeData, "codeBlock">;

const codeLead = `
# This feature is currently in private beta. Please reach out to
# founders@skyvern.com to get access.
#
# Any input you've added to the "Inputs" list is available in
# global scope, by the same name.
#
# Any top-level variable you create is assigned to the output of this block.
# e.g., if you've written 'x = 5', then 'x' is included in the block output.
`;

export const codeBlockNodeDefaultData: CodeBlockNodeData = {
  debuggable: debuggableWorkflowBlockTypes.has("code"),
  editable: true,
  label: "",
  code: codeLead,
  continueOnFailure: false,
  parameterKeys: null,
  errorCodeMapping: "null",
  prompt: "",
  steps: null,
  dataSchema: "null",
  userOwnedGoal: null,
  goalNeedsRegeneration: null,
  codeEditedByHand: null,
  totpVerificationUrl: null,
  model: null,
} as const;
