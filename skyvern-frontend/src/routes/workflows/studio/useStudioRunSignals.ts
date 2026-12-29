import type { Query } from "@tanstack/react-query";

import type { WorkflowRunApiResponse } from "@/api/types";
import { useRunCompletionToast } from "../workflowRun/useRunCompletionToast";
import { useWorkflowPermanentId } from "@/routes/workflows/WorkflowPermanentIdContext";
import { useWorkflowRunWithWorkflowQuery } from "../hooks/useWorkflowRunWithWorkflowQuery";
import { useWorkflowRunsQuery } from "../hooks/useWorkflowRunsQuery";
import { finalizedRunStatus } from "./runProjections";
import { useStudioRunId } from "./useStudioRunId";

const NO_RUNS_REFETCH_MS = 30_000;

function provedNoRuns(query: Query<WorkflowRunApiResponse[]>): boolean {
  return query.state.data?.length === 0;
}

// The runs page-1 probe: `knownHasRuns` is undefined until it has data.
// While it has proved no runs it keeps checking, so a run started elsewhere
// (schedule, trigger, API) shows up without a reload.
export function useStudioRunsProbe() {
  const workflowPermanentId = useWorkflowPermanentId();
  const {
    data: runs,
    isError,
    errorUpdatedAt,
  } = useWorkflowRunsQuery({
    workflowPermanentId,
    page: 1,
    pageSize: 1,
    refetchInterval: (query) =>
      provedNoRuns(query) ? NO_RUNS_REFETCH_MS : false,
    refetchOnWindowFocus: (query) => (provedNoRuns(query) ? "always" : false),
  });
  return {
    knownHasRuns: runs === undefined ? undefined : runs.length > 0,
    // Another observer mounting refetches and resets the status to pending, so a failure stays until data arrives.
    probeFailed: runs === undefined && (isError || errorUpdatedAt > 0),
  };
}

/**
 * The run facts the shell keys UI off: Run-tab gating, the toggle status dot
 * and label, and the first-visit pane default. `runId` is the inspected run —
 * the URL's explicit run — so the tab's label and status dot
 * always describe the same run. `knownHasRuns` stays undefined until the runs
 * page-1 probe has data, so callers can tell "no runs" from "not loaded".
 */
export function useStudioRunSignals() {
  const urlRunId = useStudioRunId();
  const { knownHasRuns } = useStudioRunsProbe();
  const runId = urlRunId;
  const { data: urlRun } = useWorkflowRunWithWorkflowQuery({
    workflowRunId: runId,
  });
  useRunCompletionToast(runId ? urlRun : undefined);
  return {
    hasRun: Boolean(urlRunId) || knownHasRuns === true,
    runId,
    runStatus: finalizedRunStatus(runId ? urlRun : undefined),
    knownHasRuns,
  };
}
