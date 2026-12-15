import { createContext, useContext } from "react";

import {
  isBlockItem,
  type WorkflowRunTimelineItem,
} from "@/routes/workflows/types/workflowRunTypes";

// False while the selection was made by the machine (the landing auto-pin or the
// live edge), so it highlights its row without opening the containers above it.
const TimelineRevealSelectionContext = createContext(true);

function useTimelineRevealsSelection(): boolean {
  return useContext(TimelineRevealSelectionContext);
}

// The block a failed, terminated or timed-out run stopped on. Its own rows and
// every container above it open unless the user toggled them.
const TimelineAutoRevealContext = createContext<string | null>(null);

function useTimelineAutoRevealBlockId(): string | null {
  return useContext(TimelineAutoRevealContext);
}

function latestStartedBlockId(
  timeline: ReadonlyArray<WorkflowRunTimelineItem>,
): string | null {
  let latest: { id: string; at: number } | null = null;
  const stack = [...timeline];
  while (stack.length > 0) {
    const item = stack.pop()!;
    if (isBlockItem(item)) {
      const at = Date.parse(item.block.created_at);
      if (!latest || at > latest.at) {
        latest = { id: item.block.workflow_run_block_id, at };
      }
    }
    stack.push(...item.children);
  }
  return latest?.id ?? null;
}

function timelineItemsContainBlockId(
  items: ReadonlyArray<WorkflowRunTimelineItem>,
  blockId: string | null,
): boolean {
  if (blockId === null) return false;
  const stack = [...items];
  while (stack.length > 0) {
    const item = stack.pop()!;
    if (isBlockItem(item) && item.block.workflow_run_block_id === blockId) {
      return true;
    }
    stack.push(...item.children);
  }
  return false;
}

export {
  TimelineAutoRevealContext,
  TimelineRevealSelectionContext,
  latestStartedBlockId,
  timelineItemsContainBlockId,
  useTimelineAutoRevealBlockId,
  useTimelineRevealsSelection,
};
