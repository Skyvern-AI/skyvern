import { Status } from "@/api/types";
import { statusIsAFailureType } from "@/routes/tasks/types";

import {
  isWorkflowRunLoopContainerBlock,
  type WorkflowRunBlock,
  type WorkflowRunTimelineItem,
} from "../../types/workflowRunTypes";
import {
  findTimelineBlockItem,
  getLoopIterationGroups,
} from "../../workflowRun/workflowTimelineUtils";
import { isEmptyRunValue } from "../runProjections";
import { frameOf, loopIterationTitle, resolveBlockView } from "./blockViews";

function hasResult(block: WorkflowRunBlock) {
  if (block.status !== Status.Completed) return false;
  const draw = frameOf(block)?.draw;
  if (draw === "page") return false;
  if (draw && draw !== "file") return true;

  // Inspect stored output only. The selected step will load its inputs and file pages.
  const view = resolveBlockView({
    block,
    definition: null,
    children: [],
    inputs: null,
    file: null,
    action: null,
    runFileUrls: [],
    parameters: [],
    mailboxNeedsReconnect: false,
    network: null,
    hidesValues: true,
  });
  return (
    view &&
    (view.made.length > 0 ||
      !isEmptyRunValue(view.value) ||
      view.link ||
      view.tag)
  );
}

function stepOf(items: WorkflowRunTimelineItem[]) {
  // Timeline siblings run newest first. A failed step wins even if the loop continued.
  let result: WorkflowRunBlock | null = null;
  let failedContainer: WorkflowRunBlock | null = null;
  const stack = [...items].reverse();
  while (stack.length) {
    const { block, children } = stack.pop()!;
    stack.push(...[...children].reverse());
    if (!block) continue;
    const failed =
      block.status && statusIsAFailureType({ status: block.status });
    if (
      isWorkflowRunLoopContainerBlock(block) ||
      block.block_type === "conditional"
    ) {
      if (failed) failedContainer ??= block;
      continue;
    }
    if (failed) return block;
    if (!result && hasResult(block)) result = block;
  }
  return failedContainer ?? result;
}

export function iterationResult(
  timeline: WorkflowRunTimelineItem[],
  loop: WorkflowRunBlock,
  index: number,
) {
  const row = findTimelineBlockItem(timeline, loop.workflow_run_block_id);
  const group = getLoopIterationGroups(row?.children ?? []).find(
    (round) => round.index === index,
  );
  if (!group) return null;
  const title =
    loopIterationTitle(loop, index, group.items) ?? `Iteration ${index + 1}`;
  return { title, loop, block: stepOf(group.items) };
}
