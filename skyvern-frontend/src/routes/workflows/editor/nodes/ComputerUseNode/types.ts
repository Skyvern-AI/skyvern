import type { Node } from "@xyflow/react";

import { RunEngine } from "@/api/types";
import { debuggableWorkflowBlockTypes } from "@/routes/workflows/types/workflowTypes";

import { NodeBaseData } from "../types";

export type ComputerUseNodeData = NodeBaseData & {
  navigationGoal: string;
  maxStepsOverride: number | null;
  engine: RunEngine | null;
  maxRetries: number | null;
  completeCriterion: string | null;
  terminateCriterion: string | null;
  parameterKeys: Array<string>;
};

export type ComputerUseNode = Node<ComputerUseNodeData, "computerUse">;

export const computerUseNodeDefaultData: ComputerUseNodeData = {
  debuggable: debuggableWorkflowBlockTypes.has("computer_use"),
  editable: true,
  label: "",
  navigationGoal: "",
  maxStepsOverride: null,
  engine: null,
  maxRetries: null,
  completeCriterion: null,
  terminateCriterion: null,
  parameterKeys: [],
  continueOnFailure: false,
  model: null,
} as const;

export function isComputerUseNode(node: Node): node is ComputerUseNode {
  return node.type === "computerUse";
}
