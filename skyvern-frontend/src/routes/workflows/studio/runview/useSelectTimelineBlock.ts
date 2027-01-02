import { useRunViewStore } from "@/store/RunViewStore";
import type { WorkflowRunBlock } from "../../types/workflowRunTypes";
import { useStudioPanes } from "../useStudioPanes";
import { useWorkflowBlockSearchStore } from "@/store/WorkflowBlockSearchStore";
import { useDocOnScreen } from "../../editor/doc/useDocOnScreen";
import { useLocateBlockStore } from "../../editor/runValidation/useLocateBlockStore";
import { resolveTimelineBlockJumpNodeId } from "./timelineBlockJump";

/** Pins a step or one of its actions. An open editor focuses the step too, if its label is unique on the canvas. */
export function useSelectTimelineBlock() {
  const pinFrame = useRunViewStore((s) => s.pinFrame);
  const { panes: studioPanes } = useStudioPanes();
  const docOnScreen = useDocOnScreen();
  return (block: WorkflowRunBlock, actionId?: string) => {
    pinFrame(actionId ?? block.workflow_run_block_id);
    const handle = useWorkflowBlockSearchStore.getState().handle;
    if (!handle) {
      return;
    }
    const nodeId = resolveTimelineBlockJumpNodeId({
      editorOpen: studioPanes.includes("editor"),
      targets: handle.getTargets(),
      label: block.label,
    });
    if (!nodeId) return;
    // The canvas stays mounted behind the Doc; the Doc scrolls to and flashes a located block instead.
    if (docOnScreen) useLocateBlockStore.getState().requestLocate(nodeId);
    else handle.focusBlock(nodeId);
  };
}
