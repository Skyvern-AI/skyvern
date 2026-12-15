import type { ActionsApiResponse } from "@/api/types";
import {
  isAction,
  isObserverThought,
  isWorkflowRunBlock,
  type WorkflowRunBlock,
  type WorkflowRunTimelineItem,
} from "../../types/workflowRunTypes";
import type { WorkflowRunOverviewActiveElement } from "../../workflowRun/WorkflowRunOverview";
import {
  findBlockSurroundingAction,
  findBlockSurroundingThought,
} from "../../workflowRun/workflowTimelineUtils";

type CardSelection = {
  block: WorkflowRunBlock;
  action: ActionsApiResponse | null;
};

function resolveCardSelection(
  activeItem: WorkflowRunOverviewActiveElement,
  timeline: Array<WorkflowRunTimelineItem>,
): CardSelection | null {
  if (activeItem === null || activeItem === "stream") return null;
  if (isAction(activeItem)) {
    const block = findBlockSurroundingAction(timeline, activeItem.action_id);
    return block ? { block, action: activeItem } : null;
  }
  if (isObserverThought(activeItem)) {
    const block = findBlockSurroundingThought(timeline, activeItem.thought_id);
    return block ? { block, action: null } : null;
  }
  if (isWorkflowRunBlock(activeItem)) {
    return { block: activeItem, action: null };
  }
  return null;
}

export { resolveCardSelection };
