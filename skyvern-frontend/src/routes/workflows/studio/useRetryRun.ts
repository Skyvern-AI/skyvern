import { useNavigate, useSearchParams } from "react-router-dom";

import { useWorkflowPermanentId } from "@/routes/workflows/WorkflowPermanentIdContext";
import { runIsLogicallyFinal } from "@/routes/workflows/workflowRun/runRetryState";
import { useWorkflowRunWithWorkflowQuery } from "../hooks/useWorkflowRunWithWorkflowQuery";
import { getRerunNavigationState } from "../utils";
import { useStudioWorkflowDeletedAt } from "./StudioShellContext";
import { useStudioInspectedRun } from "./useStudioInspectedRun";

/** Opens the run form with the inspected run's inputs. Undefined where the run can't be repeated. */
export function useRetryRun() {
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();
  const workflowPermanentId = useWorkflowPermanentId();
  const { runId } = useStudioInspectedRun();
  const { data: workflowRun } = useWorkflowRunWithWorkflowQuery({
    workflowRunId: runId,
  });
  const workflowDeleted = useStudioWorkflowDeletedAt() !== null;
  // ?bl= marks a block-scoped run; "Retry" would rerun the whole workflow,
  // so suppress that CTA for block runs (the block is rerun from the editor).
  if (workflowDeleted || searchParams.has("bl")) return;
  const to = `/agents/${workflowPermanentId}/run`;
  const state =
    workflowRun &&
    runIsLogicallyFinal(workflowRun) &&
    workflowRun.task_v2 === null
      ? getRerunNavigationState(workflowRun)
      : undefined;
  return { to, state, retry: () => navigate(to, { state }) };
}
