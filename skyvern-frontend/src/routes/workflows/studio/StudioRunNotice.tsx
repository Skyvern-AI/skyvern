import { ReaderIcon } from "@radix-ui/react-icons";

import { useWorkflowRunWithWorkflowQuery } from "../hooks/useWorkflowRunWithWorkflowQuery";
import { runIsLogicallyFinal } from "../workflowRun/runRetryState";
import {
  useStudioGlobalWorkflow,
  useStudioWorkflowDeletedAt,
} from "./StudioShellContext";
import { useStudioRunId } from "./useStudioRunId";

export function StudioRunNotice() {
  const runId = useStudioRunId();
  const { data: run } = useWorkflowRunWithWorkflowQuery({
    workflowRunId: runId,
  });
  const isGlobalWorkflow = useStudioGlobalWorkflow();
  const canEdit =
    useStudioWorkflowDeletedAt() === null && isGlobalWorkflow === false;
  if (!runId) return null;
  const kind = !run
    ? "a run"
    : runIsLogicallyFinal(run)
      ? "a past run"
      : "a live run";
  return (
    <div
      data-testid="studio-run-notice"
      className="flex shrink-0 items-center gap-2 border-b border-border bg-slate-elevation2 px-4 py-1.5 text-xs text-muted-foreground max-[719px]:px-3 max-[719px]:text-[13px]"
    >
      <ReaderIcon className="size-3.5 shrink-0" aria-hidden />
      <p>
        <span className="font-medium text-foreground">Viewing {kind}.</span>
        {canEdit ? " Edits apply to the next run." : null}
      </p>
    </div>
  );
}
