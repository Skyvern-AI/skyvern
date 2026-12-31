import { StatusDot } from "../../workflowRun/StatusDot";
import type { BlockInPane } from "./BlockResultViews";
import { recordOf, textOf } from "./blockResult";
import { STOP_TITLE } from "./stepAnswers";

export function StopResult({ result: { block } }: { result: BlockInPane }) {
  const reason =
    textOf(block.failure_reason) ?? textOf(recordOf(block.output).reason);
  return (
    <div className="size-full min-w-0 space-y-3 overflow-auto p-6 text-foreground">
      <h2 className="flex items-center gap-2 text-2xl font-semibold [&_svg]:size-6">
        <StatusDot status={block.status} isFinalized />
        {STOP_TITLE}
      </h2>
      {reason ? (
        <p className="max-w-[65ch] whitespace-pre-wrap break-words text-base">
          {reason}
        </p>
      ) : null}
    </div>
  );
}
