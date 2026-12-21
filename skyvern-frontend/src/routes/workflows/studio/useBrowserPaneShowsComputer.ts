import { useEffect } from "react";

import { useFeatureFlag } from "@/hooks/useFeatureFlag";
import { useStudioBrowserStore } from "@/store/useStudioBrowserStore";
import { useWorkflowHasChangesStore } from "@/store/WorkflowHasChangesStore";
import { DESKTOP_MACHINES_FLAG } from "@/util/featureFlags";

import { useWorkflowRunWithWorkflowQuery } from "../hooks/useWorkflowRunWithWorkflowQuery";
import {
  isNestedLoopWorkflowBlock,
  type WorkflowApiResponse,
  type WorkflowBlock,
} from "../types/workflowTypes";
import { runIsCancellable } from "../workflowRun/runRetryState";

function containsComputerUseBlock(blocks: Array<WorkflowBlock>): boolean {
  return blocks.some(
    (block) =>
      block.block_type === "computer_use" ||
      (isNestedLoopWorkflowBlock(block) &&
        containsComputerUseBlock(block.loop_blocks)),
  );
}

// A running run keeps the name its own blocks give it, so editing the draft
// mid-run doesn't rename the pane that is showing that run.
export function useBrowserPaneShowsComputer(
  workflow: WorkflowApiResponse,
  runId: string | undefined,
): boolean {
  const enabled = useFeatureFlag(DESKTOP_MACHINES_FLAG) === true;
  const editorHasComputerUse = useWorkflowHasChangesStore(
    (s) => s.editorHasComputerUseBlock,
  );
  const { data: run } = useWorkflowRunWithWorkflowQuery({
    workflowRunId: runId,
    enabled,
  });
  const runningRunBlocks =
    run && runIsCancellable(run)
      ? run.workflow.workflow_definition.blocks
      : null;

  if (!enabled) {
    return false;
  }
  if (runningRunBlocks) {
    return containsComputerUseBlock(runningRunBlocks);
  }
  return (
    editorHasComputerUse ??
    containsComputerUseBlock(workflow.workflow_definition.blocks)
  );
}

export function usePublishBrowserPaneShowsComputer(
  workflow: WorkflowApiResponse,
  runId: string | undefined,
): void {
  const showsComputer = useBrowserPaneShowsComputer(workflow, runId);
  useEffect(() => {
    useStudioBrowserStore.setState({ showsComputer });
  }, [showsComputer]);
  useEffect(
    () => () => useStudioBrowserStore.setState({ showsComputer: false }),
    [],
  );
}
