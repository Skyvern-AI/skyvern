import { RunView } from "./runview/RunView";
import { useRetryRun } from "./useRetryRun";
import { useStudioInspectedRun } from "./useStudioInspectedRun";
import { useStudioPanes } from "./useStudioPanes";
import {
  useStudioGlobalWorkflow,
  useStudioWorkflowDeletedAt,
} from "./StudioShellContext";
import { useDocOnScreen } from "../editor/doc/useDocOnScreen";

/**
 * Overview pane of the studio shell — the run timeline + run-data view (the
 * Browser pane owns the visuals). Shows the run in the URL when present,
 * otherwise the workflow's most recent run.
 */
export function RunTab() {
  const { openPane, panes } = useStudioPanes();
  // The Run pane stays mounted while closed; behind the Doc, its selection must not reach the URL,
  // or a reload opens the run layout instead of the Doc.
  const docOwnsEditor = useDocOnScreen();
  const mirrorSelectionToUrl = !(docOwnsEditor && !panes.includes("overview"));
  const { runId, pending } = useStudioInspectedRun();
  // Fix (Ember) and Retry both mutate/rerun the workflow — gone with the
  // source agent, so the CTAs go too (the run stays viewable).
  const workflowDeleted = useStudioWorkflowDeletedAt() !== null;
  const globalWorkflow = useStudioGlobalWorkflow();
  const rerun = useRetryRun();

  return (
    <RunView
      workflowRunId={runId}
      runIdPending={pending}
      mirrorSelectionToUrl={mirrorSelectionToUrl}
      onFix={
        workflowDeleted || globalWorkflow || !runId
          ? undefined
          : (failingLabel) => {
              // One replace-navigation opens the pane and arms the action via
              // location.state, so the pane write can't race a state-only navigation.
              openPane("ember", {
                state: {
                  emberAction: {
                    kind: "diagnose_run",
                    workflowRunId: runId,
                    nonce: crypto.randomUUID(),
                  },
                },
                selectedBlockLabel: failingLabel ?? null,
              });
            }
      }
      onRetry={rerun?.retry}
      milestoneRerun={rerun}
    />
  );
}
