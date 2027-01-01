import { ReaderIcon } from "@radix-ui/react-icons";
import { useSearchParams } from "react-router-dom";

import { useWorkflowRunWithWorkflowQuery } from "../hooks/useWorkflowRunWithWorkflowQuery";
import { runIsLogicallyFinal } from "../workflowRun/runRetryState";
import { SYSTEM_RUN_FOCUS_PARAM, WORKFLOW_AUTHORING_PANES } from "./panes";
import {
  useStudioGlobalWorkflow,
  useStudioShellContext,
  useStudioWorkflowDeletedAt,
} from "./StudioShellContext";
import { useStudioRunId } from "./useStudioRunId";

export function StudioRunNotice() {
  const runId = useStudioRunId();
  const [searchParams] = useSearchParams();
  const { isPaneOnScreen } = useStudioShellContext();
  const { data: run } = useWorkflowRunWithWorkflowQuery({
    workflowRunId: runId,
  });
  const isGlobalWorkflow = useStudioGlobalWorkflow();
  const canEdit =
    useStudioWorkflowDeletedAt() === null && isGlobalWorkflow === false;
  const authoring = WORKFLOW_AUTHORING_PANES.some((id) => isPaneOnScreen?.(id));
  const isTestRun =
    searchParams.has("bl") || searchParams.has(SYSTEM_RUN_FOCUS_PARAM);
  if (!runId || !authoring || isTestRun) return null;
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
        {canEdit ? " Edits don't change this run." : null}
      </p>
    </div>
  );
}
