import type { WorkflowRunStatusApiResponseWithWorkflow } from "@/api/types";
import { fileKey } from "@/store/RunViewStore";

import type { WorkflowParameterSensitivity } from "../../types/workflowTypes";

type WorkflowRun = WorkflowRunStatusApiResponseWithWorkflow | undefined;

/** The server says whether an agent above this run has a marked input. */
export function isMarkedAbove(run: WorkflowRun): boolean {
  return ![undefined, false].includes(run?.marked_input_above);
}

/** Whether the run's agent has an input with one of these marks. Until the run is loaded, it may have one. */
export function hasInputMarked(
  run: WorkflowRun,
  marks: Array<WorkflowParameterSensitivity>,
): boolean {
  const inputs = run?.workflow?.workflow_definition?.parameters;
  return (
    !inputs ||
    inputs.some(
      (input) =>
        input.parameter_type === "workflow" &&
        input.sensitivity !== undefined &&
        marks.includes(input.sensitivity),
    )
  );
}

/** Whether the files of the run, and what was written into them, wait for a click. */
export function filesStayClosed(run: WorkflowRun): boolean {
  return isMarkedAbove(run) || hasInputMarked(run, ["redacted", "secret"]);
}

/** The same for one step's values. The click that opens its first file shows them, too. */
export function valuesStayClosed(
  run: WorkflowRun,
  openedFiles: ReadonlyArray<string>,
  workflowRunBlockId: string,
): boolean {
  return (
    filesStayClosed(run) &&
    !openedFiles.includes(fileKey(workflowRunBlockId, 0))
  );
}
