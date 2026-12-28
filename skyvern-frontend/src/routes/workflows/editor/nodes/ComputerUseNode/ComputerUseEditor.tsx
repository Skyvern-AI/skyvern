import { useNodesData } from "@xyflow/react";

import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { WorkflowBlockInputTextarea } from "@/components/WorkflowBlockInputTextarea";

import { useUpdate } from "../../useUpdate";
import { ComputerUseNode, ComputerUseNodeData } from "./types";

function ComputerUseEditor({ blockId }: { blockId: string }) {
  const nodeSlice = useNodesData<ComputerUseNode>(blockId);
  if (!nodeSlice || nodeSlice.type !== "computerUse") {
    return null;
  }
  return <ComputerUseEditorBody blockId={blockId} data={nodeSlice.data} />;
}

function ComputerUseEditorBody({
  blockId,
  data,
}: {
  blockId: string;
  data: ComputerUseNodeData;
}) {
  const update = useUpdate<ComputerUseNodeData>({
    id: blockId,
    editable: data.editable,
  });

  return (
    <div data-testid="computer-use-block-form" className="space-y-4">
      <div className="space-y-2">
        <Label className="text-xs text-tertiary-foreground">Prompt</Label>
        <WorkflowBlockInputTextarea
          nodeId={blockId}
          onChange={(value) => update({ navigationGoal: value })}
          value={data.navigationGoal}
          placeholder="e.g. Open Notes and create a note that says hello"
          className="nopan text-xs"
        />
      </div>
      <div className="space-y-2">
        <Label className="text-xs text-tertiary-foreground">Max Steps</Label>
        <Input
          type="number"
          placeholder="Default"
          className="nopan w-52 text-xs"
          min="1"
          value={data.maxStepsOverride ?? ""}
          onChange={(event) => {
            update({
              maxStepsOverride:
                event.target.value === "" ? null : Number(event.target.value),
            });
          }}
        />
      </div>
    </div>
  );
}

export { ComputerUseEditor };
