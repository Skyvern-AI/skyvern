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

// The block a failed, terminated or timed-out run stopped on, or the running
// block of a run followed live. Its own rows and every container above it open
// unless the user toggled them; for a followed run, rows it opened close again
// once the run moves past them or ends.
const TimelineAutoRevealContext = createContext<{
  blockId: string | null;
  followsLive: boolean;
}>({ blockId: null, followsLive: false });

function useTimelineAutoRevealBlockId(): string | null {
  return useContext(TimelineAutoRevealContext).blockId;
}

function useTimelineFollowsLive(): boolean {
  return useContext(TimelineAutoRevealContext).followsLive;
}

function latestStartedBlockId(
  timeline: ReadonlyArray<WorkflowRunTimelineItem>,
): string | null {
  let latest: { id: string; at: number; depth: number } | null = null;
  const stack = timeline.map((item) => ({ item, depth: 0 }));
  while (stack.length > 0) {
    const { item, depth } = stack.pop()!;
    if (isBlockItem(item)) {
      const at = Date.parse(item.block.created_at);
      // Date.parse keeps milliseconds only, so a container and the child it
      // starts can tie; the child is the one running.
      if (
        !latest ||
        at > latest.at ||
        (at === latest.at && depth > latest.depth)
      ) {
        latest = { id: item.block.workflow_run_block_id, at, depth };
      }
    }
    stack.push(
      ...item.children.map((child) => ({ item: child, depth: depth + 1 })),
    );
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
  useTimelineFollowsLive,
  useTimelineRevealsSelection,
};
