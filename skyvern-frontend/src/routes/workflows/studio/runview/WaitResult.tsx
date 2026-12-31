import { Status } from "@/api/types";
import { compactLocalDateTime, parseServerDate } from "@/util/timeFormat";
import { WorkflowBlockIcon } from "../../editor/nodes/WorkflowBlockIcon";
import type { BlockInPane } from "./BlockResultViews";
import { StepFailure } from "./StepFailure";
import { waitSeconds, waitTitle } from "./stepAnswers";

function WaitTimes({ block, definition, runStartedAt }: BlockInPane) {
  const began = parseServerDate(block.created_at);
  if (!began) return null;
  const start = parseServerDate(runStartedAt);
  const seconds = waitSeconds(block, definition);
  // The server can change the row after the wait, so its own time counts only when nobody knows how long the wait was.
  const end =
    block.status !== Status.Completed
      ? null
      : seconds !== null
        ? new Date(began.getTime() + seconds * 1000)
        : parseServerDate(block.modified_at);
  const showDate =
    (start && start.toDateString() !== began.toDateString()) ||
    (end && end.toDateString() !== began.toDateString());
  const format = (date: Date) =>
    showDate
      ? compactLocalDateTime(date.toISOString())
      : date.toLocaleTimeString(undefined, {
          hour: "numeric",
          minute: "2-digit",
        });
  return (
    <dl className="grid grid-cols-2 gap-x-4 gap-y-5">
      <div className="space-y-1">
        <dt className="text-sm text-muted-foreground">Began</dt>
        <dd className="text-lg tabular-nums">{format(began)}</dd>
      </div>
      {end ? (
        <div className="space-y-1">
          <dt className="text-sm text-muted-foreground">Went on</dt>
          <dd className="text-lg tabular-nums">{format(end)}</dd>
        </div>
      ) : null}
    </dl>
  );
}

export function WaitResult({ result }: { result: BlockInPane }) {
  const { block, definition, view } = result;
  return (
    <div className="flex size-full min-w-0 flex-col gap-7 overflow-auto p-6 text-foreground">
      {view?.failed ? (
        <StepFailure
          status={block.status}
          reason={view.sentence}
          detail={view.detail}
        />
      ) : (
        <>
          <h2 className="flex items-center gap-2 text-2xl font-semibold">
            <WorkflowBlockIcon
              workflowBlockType="wait"
              className="size-6 shrink-0 text-muted-foreground"
            />
            {waitTitle(block, definition)}
          </h2>
          <WaitTimes {...result} />
        </>
      )}
    </div>
  );
}
