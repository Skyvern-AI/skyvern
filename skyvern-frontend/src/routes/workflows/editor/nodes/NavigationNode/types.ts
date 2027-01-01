import type { Node } from "@xyflow/react";
import { NodeBaseData } from "../types";
import { RunEngine } from "@/api/types";
import { debuggableWorkflowBlockTypes } from "@/routes/workflows/types/workflowTypes";

export const MAX_STEPS_DEFAULT = 25;

export type NavigationNodeData = NodeBaseData & {
  completeVerification?: boolean;
  completeCriterionIsUntrusted?: boolean;
  url: string;
  navigationGoal: string;
  errorCodeMapping: string;
  completeCriterion: string;
  terminateCriterion: string;
  engine: RunEngine | null;
  maxRetries: number | null;
  maxStepsOverride: number | null;
  allowDownloads: boolean;
  downloadSuffix: string | null;
  parameterKeys: Array<string>;
  totpVerificationUrl: string | null;
  totpIdentifier: string | null;
  disableCache: boolean;
  includeActionHistoryInVerification: boolean;
  legacyV2Available: boolean;
  // V2-specific fields (used when engine is SkyvernV2)
  prompt: string;
  maxSteps: number | null;
  // A navigation block that is stored on the 2.0 engine: shown in V2 mode, saved as a navigation block, so an
  // engine switch keeps the settings that only the other engines' form shows.
  storedAsNavigation?: boolean;
};

export type NavigationNode = Node<NavigationNodeData, "navigation">;

export const navigationNodeDefaultData: NavigationNodeData = {
  debuggable: debuggableWorkflowBlockTypes.has("navigation"),
  label: "",
  url: "",
  navigationGoal: "",
  completeCriterion: "",
  terminateCriterion: "",
  errorCodeMapping: "null",
  model: null,
  engine: null,
  maxRetries: null,
  maxStepsOverride: null,
  allowDownloads: false,
  downloadSuffix: null,
  editable: true,
  parameterKeys: [],
  totpVerificationUrl: null,
  totpIdentifier: null,
  continueOnFailure: false,
  disableCache: false,
  includeActionHistoryInVerification: false,
  legacyV2Available: false,
  ignoreWorkflowSystemPrompt: false,
  // V2-specific fields
  prompt: "",
  maxSteps: MAX_STEPS_DEFAULT,
} as const;

export function isNavigationNode(node: Node): node is NavigationNode {
  return node.type === "navigation";
}

/** A step on the 2.0 engine is saved as a Task V2 step, unless it is stored as a navigation step. */
export function isSavedAsTaskV2(data: NavigationNodeData): boolean {
  return data.engine === RunEngine.SkyvernV2 && !data.storedAsNavigation;
}

/** What changes when a step leaves the 2.0 engine, whose form has its own fields for the goal and the limit. */
export function leaveV2Engine(
  data: NavigationNodeData,
): Partial<NavigationNodeData> {
  return {
    navigationGoal: data.prompt || data.navigationGoal,
    prompt: "",
    maxSteps: MAX_STEPS_DEFAULT,
    ...(data.storedAsNavigation && { maxStepsOverride: data.maxSteps }),
  };
}
