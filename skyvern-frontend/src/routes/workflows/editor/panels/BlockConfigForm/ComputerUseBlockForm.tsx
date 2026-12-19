import { useReactFlow } from "@xyflow/react";
import { useEffect, useMemo } from "react";

import { usePendingCommitsStore } from "@/store/PendingCommitsStore";

import { AppNode, isWorkflowBlockNode } from "../../nodes";
import { ComputerUseEditor } from "../../nodes/ComputerUseNode/ComputerUseEditor";
import { ComputerUseNode } from "../../nodes/ComputerUseNode/types";
import { useDebouncedSidebarSave } from "../useDebouncedSidebarSave";

function ComputerUseBlockForm({ blockId }: { blockId: string }) {
  const reactFlowInstance = useReactFlow<AppNode>();
  const node = reactFlowInstance.getNode(blockId);

  if (!node || !isWorkflowBlockNode(node) || node.type !== "computerUse") {
    return null;
  }

  return (
    <ComputerUseBlockFormBody
      blockId={blockId}
      node={node as ComputerUseNode}
    />
  );
}

function ComputerUseBlockFormBody({
  blockId,
  node,
}: {
  blockId: string;
  node: ComputerUseNode;
}) {
  const debounceValue = useMemo(
    () => ({
      navigationGoal: node.data.navigationGoal,
      maxStepsOverride: node.data.maxStepsOverride,
    }),
    [node.data.navigationGoal, node.data.maxStepsOverride],
  );
  const { commit } = useDebouncedSidebarSave({
    blockId,
    value: debounceValue,
  });

  useEffect(() => {
    usePendingCommitsStore.getState().register(blockId, commit);
    return () => {
      usePendingCommitsStore.getState().unregister(blockId);
    };
  }, [blockId, commit]);

  return <ComputerUseEditor blockId={blockId} />;
}

export { ComputerUseBlockForm };
