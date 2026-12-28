import type { WorkflowApiResponse } from "../types/workflowTypes";

type SaveHint = Pick<
  WorkflowApiResponse,
  "version" | "viewer_has_saved" | "saved_by_another_person"
>;

export function unchangedSaveAction(
  workflow: SaveHint | undefined,
  baseVersion: number | undefined,
): "none" | "save" | "confirm" {
  if (
    !workflow ||
    workflow.viewer_has_saved !== false ||
    (baseVersion !== undefined && baseVersion !== workflow.version)
  )
    return "none";
  return workflow.saved_by_another_person === true ? "confirm" : "save";
}
