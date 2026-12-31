import { ActionTypes, Status, type WorkflowRunAttempt } from "@/api/types";
import {
  isWorkflowRunLoopContainerBlock,
  type WorkflowRunBlock,
  type WorkflowRunTimelineItem,
} from "../../types/workflowRunTypes";
import { isTaskVariantBlock } from "../../types/workflowTypes";
import { resolveTimelineItemAttempt } from "../../workflowRun/runRetryState";

export function stepsAround(
  selectedBlock: WorkflowRunBlock,
  item: WorkflowRunTimelineItem,
  timeline: WorkflowRunTimelineItem[],
  attempts: WorkflowRunAttempt[],
) {
  const next: WorkflowRunBlock[] = [];
  let firstBrowserStep = true;
  const attempt = resolveTimelineItemAttempt(item, attempts);
  const start = Date.parse(selectedBlock.created_at);
  const stack = [...timeline];
  while (stack.length) {
    const row = stack.pop()!;
    stack.push(...row.children);
    const block = row.block;
    if (
      block &&
      block.workflow_run_id === selectedBlock.workflow_run_id &&
      !isWorkflowRunLoopContainerBlock(block) &&
      block.block_type !== "conditional" &&
      resolveTimelineItemAttempt(row, attempts) === attempt
    ) {
      const time = Date.parse(block.created_at);
      if (time > start) next.push(block);
      if (
        firstBrowserStep &&
        time < start &&
        block.status !== Status.Skipped &&
        (isTaskVariantBlock(block) ||
          block.block_type === "print_page" ||
          block.actions?.some(
            (action) => action.action_type !== ActionTypes.NullAction,
          ))
      ) {
        firstBrowserStep = false;
      }
    }
  }
  next.sort((a, b) => Date.parse(a.created_at) - Date.parse(b.created_at));
  return { next, firstBrowserStep };
}
