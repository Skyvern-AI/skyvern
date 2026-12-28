import { workflowBlockTitle } from "../editor/nodes/types";
import { WorkflowBlockIcon } from "../editor/nodes/WorkflowBlockIcon";
import { WorkflowBlock } from "../types/workflowTypes";
import { StatusDot } from "./StatusDot";
import { type UnexecutedBlockReason } from "./workflowTimelineUtils";

type Props = {
  block: WorkflowBlock;
  depth?: number;
  reason: UnexecutedBlockReason;
};

const INDENT_PX = 14;
const MAX_INDENT_RAIL_DEPTH = 6;
const RAIL_HIGHLIGHT_OFFSET_PX = INDENT_PX / 2;
const RAIL_CONTENT_PADDING_PX = INDENT_PX - 1;

const railHighlightStyle = {
  marginLeft: `-${RAIL_HIGHLIGHT_OFFSET_PX}px`,
  paddingLeft: `${RAIL_CONTENT_PADDING_PX}px`,
};

function IndentRails({ depth }: { depth: number }) {
  // Cap rails so deeply nested skipped/unreached rows stay readable.
  const rails = Math.min(depth, MAX_INDENT_RAIL_DEPTH);
  return (
    <>
      {Array.from({ length: rails }).map((_, i) => (
        <div
          key={i}
          className="relative shrink-0 self-stretch"
          style={{ width: `${INDENT_PX}px` }}
        >
          <div className="absolute inset-y-0 left-1/2 w-px bg-border" />
        </div>
      ))}
    </>
  );
}

const unexecutedReasonText: Record<UnexecutedBlockReason, string> = {
  branch_not_taken: "Didn't run: its conditional branch was not taken",
  not_reached: "Didn't run: the run ended before reaching this block",
};

function WorkflowRunTimelineUnexecutedBlockItem({
  block,
  depth = 0,
  reason,
}: Props) {
  const blockTypeTitle = workflowBlockTitle[block.block_type];
  const blockName = block.label.trim() ? block.label : blockTypeTitle;
  const reasonText = unexecutedReasonText[reason];

  return (
    <div className="min-w-0" title={reasonText}>
      <div className="flex min-h-[28px] items-stretch text-xs">
        <IndentRails depth={depth} />
        <div
          className="flex min-w-0 flex-1 items-center gap-1.5 rounded-r py-1 pr-1.5"
          style={railHighlightStyle}
        >
          <div className="size-4 shrink-0" />
          <div className="flex min-w-0 flex-1 items-center gap-1.5">
            <span
              className="flex size-3.5 shrink-0 items-center justify-center"
              aria-hidden="true"
            >
              <StatusDot status={null} isFinalized />
            </span>
            <span
              title={blockTypeTitle}
              role="img"
              aria-label={blockTypeTitle}
              className="shrink-0"
            >
              <WorkflowBlockIcon
                workflowBlockType={block.block_type}
                className="size-3.5 text-muted-foreground"
              />
            </span>
            {/* Empty slot where ran rows show #N, so names line up. */}
            <span className="w-7 shrink-0" aria-hidden="true" />
            <span className="min-w-0 flex-1 truncate text-muted-foreground">
              {blockName}
            </span>
            <span className="sr-only">{reasonText}</span>
          </div>
        </div>
      </div>
    </div>
  );
}

export { WorkflowRunTimelineUnexecutedBlockItem };
