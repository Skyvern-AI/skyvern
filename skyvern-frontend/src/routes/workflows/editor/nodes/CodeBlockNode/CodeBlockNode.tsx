import { Handle, NodeProps, Position } from "@xyflow/react";
import { useMemo } from "react";
import { useParams } from "react-router-dom";

import { statusIsRunningOrQueued } from "@/routes/tasks/types";
import { useWorkflowRunQuery } from "@/routes/workflows/hooks/useWorkflowRunQuery";
import { cn } from "@/util/utils";

import { useCollapseContext } from "../../collapse/CollapseContext";
import { NodeBody } from "../../collapse/NodeBody";
import { BuildModeOnly } from "../BuildModeOnly";
import { CodeBlockEditor } from "./CodeBlockEditor";
import { CodeBlockWarningsNotice } from "./CodeBlockWarningsNotice";
import { useCodeBlockWarnings } from "./useCodeBlockWarnings";
import { NodeHeader } from "../components/NodeHeader";
import { getCodeBlockTitle } from "../types";
import type { CodeBlockNode } from "./types";

function CodeBlockNode({ id, data }: NodeProps<CodeBlockNode>) {
  const { editable, label } = data;
  const { blockLabel: urlBlockLabel } = useParams();
  const { data: workflowRun } = useWorkflowRunQuery();
  const { open } = useCollapseContext();
  const blockTitle = getCodeBlockTitle({ prompt: data.prompt });
  const warnings = useCodeBlockWarnings(
    useMemo(() => [{ label, code: data.code }], [label, data.code]),
  );
  const workflowRunIsRunningOrQueued =
    workflowRun && statusIsRunningOrQueued(workflowRun);
  const thisBlockIsTargetted =
    urlBlockLabel !== undefined && urlBlockLabel === label;
  const thisBlockIsPlaying =
    workflowRunIsRunningOrQueued && thisBlockIsTargetted;

  return (
    <div>
      <Handle
        type="source"
        position={Position.Bottom}
        id="a"
        className="opacity-0"
      />
      <Handle
        type="target"
        position={Position.Top}
        id="b"
        className="opacity-0"
      />
      <div
        className={cn(
          "transform-origin-center w-[30rem] space-y-4 rounded-xl bg-slate-elevation3 px-6 py-4 transition-shadow motion-reduce:transition-none",
          open ? "shadow-md" : "shadow-sm",
          {
            "pointer-events-none": thisBlockIsPlaying,
            "bg-background outline outline-2 outline-ring":
              thisBlockIsTargetted,
          },
        )}
      >
        <NodeHeader
          blockLabel={label}
          editable={editable}
          nodeId={id}
          totpIdentifier={null}
          totpUrl={null}
          type="code"
          blockTitle={blockTitle}
        />
        <CodeBlockWarningsNotice warnings={warnings} />
        <NodeBody>
          <BuildModeOnly>
            <CodeBlockEditor blockId={id} />
          </BuildModeOnly>
        </NodeBody>
      </div>
    </div>
  );
}

export { CodeBlockNode };
