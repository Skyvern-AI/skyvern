import { statusIsAFailureType } from "@/routes/tasks/types";
import {
  isBlockItem,
  type WorkflowRunBlock,
  type WorkflowRunTimelineItem,
} from "@/routes/workflows/types/workflowRunTypes";
import { flattenTimelineChronologically } from "@/routes/workflows/workflowRun/workflowTimelineUtils";

function isCodeBlock(item: WorkflowRunTimelineItem): boolean {
  return isBlockItem(item) && item.block.block_type === "code";
}

/**
 * The block the run died on: the last failed block in walk order that
 * was allowed to end the run (continue_on_failure blocks can't). The walk takes
 * top-level items oldest-first and descends into each before moving on, so a
 * failed container yields to its failing leaf. That ordering is what makes the
 * last match the culprit — a run stops at the block that killed it, so there is
 * normally only one.
 *
 * Prefer the pre-finally failure: a finally block may run after it and fail on
 * its own. If there is no earlier failure, though, the failed finally block is
 * the only useful jump target.
 *
 * A code block's only children are its "Fallback to AI" attempt, so a failed
 * code block is the culprit even when that fallback also failed.
 */
export function failingBlock(
  timeline: ReadonlyArray<WorkflowRunTimelineItem> | undefined,
  finallyBlockLabel: string | null = null,
): WorkflowRunBlock | null {
  if (!timeline) {
    return null;
  }
  let found: WorkflowRunBlock | null = null;
  let finallyFailure: WorkflowRunBlock | null = null;
  const walk = (items: ReadonlyArray<WorkflowRunTimelineItem>): void => {
    for (const item of items) {
      if (
        isBlockItem(item) &&
        item.block.status &&
        statusIsAFailureType({ status: item.block.status }) &&
        !item.block.continue_on_failure
      ) {
        if (finallyBlockLabel && item.block.label === finallyBlockLabel) {
          finallyFailure = item.block;
        } else {
          found = item.block;
        }
      }
      if (item.children.length > 0 && !isCodeBlock(item)) {
        walk(item.children);
      }
    }
  };
  walk(flattenTimelineChronologically([...timeline]));
  return found ?? finallyFailure;
}

// Oldest first; a failed container counts only when none of its children failed, so a loop that
// failed because one iteration did counts once.
export function failedBlockRuns(
  timeline: ReadonlyArray<WorkflowRunTimelineItem> | undefined,
): Array<WorkflowRunBlock> {
  const walk = (
    items: ReadonlyArray<WorkflowRunTimelineItem>,
  ): Array<WorkflowRunBlock> =>
    items.flatMap((item) => {
      const nested = isCodeBlock(item) ? [] : walk(item.children);
      if (nested.length > 0) {
        return nested;
      }
      return isBlockItem(item) &&
        item.block.status &&
        statusIsAFailureType({ status: item.block.status })
        ? [item.block]
        : [];
    });
  return timeline ? walk(flattenTimelineChronologically([...timeline])) : [];
}
