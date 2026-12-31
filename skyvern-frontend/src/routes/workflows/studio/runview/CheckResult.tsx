import { Status } from "@/api/types";

import { StatusDot } from "../../workflowRun/StatusDot";
import type { BlockInPane } from "./BlockResultViews";
import { StepFailure } from "./StepFailure";
import { filledIn, recordOf, textOf } from "./blockResult";

export function CheckResult({ result }: { result: BlockInPane }) {
  const { block, view } = result;
  const passed = block.status === Status.Completed;
  const verdict = passed || block.status === Status.Terminated;
  const reason = passed
    ? (textOf(block.finish_reason) ?? textOf(block.actions?.[0]?.reasoning))
    : (textOf(block.failure_reason) ??
      textOf(recordOf(block.output).failure_reason) ??
      textOf(recordOf(block.output).reason) ??
      textOf(block.actions?.[0]?.reasoning));
  const criteria = [
    ["Passes if", filledIn(block.complete_criterion)],
    ["Stops if", filledIn(block.terminate_criterion)],
  ] as const;

  return (
    <div className="flex size-full min-w-0 flex-col gap-7 overflow-auto p-6 text-foreground">
      {verdict ? (
        <section className="shrink-0 space-y-2">
          <h2 className="flex items-center gap-2 text-2xl font-semibold [&_svg]:size-6">
            <StatusDot status={block.status} isFinalized />
            {passed ? "Passed" : "Didn't pass"}
          </h2>
          {reason ? (
            <p className="max-w-prose whitespace-pre-wrap break-words text-base">
              {reason}
            </p>
          ) : null}
        </section>
      ) : view ? (
        <StepFailure
          status={block.status}
          reason={view.sentence}
          detail={view.detail}
        />
      ) : null}
      {criteria.map(([label, criterion]) =>
        criterion ? (
          <section key={label} className="shrink-0 space-y-1">
            <h3 className="text-sm text-muted-foreground">{label}</h3>
            <p className="max-w-prose whitespace-pre-wrap break-words text-base">
              {criterion}
            </p>
          </section>
        ) : null,
      )}
    </div>
  );
}
