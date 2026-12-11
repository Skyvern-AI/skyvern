import type { ActionsApiResponse } from "@/api/types";
import type { WorkflowRunBlock } from "../../types/workflowRunTypes";

function isSameStepInstance(
  previousAction: ActionsApiResponse | null,
  action: ActionsApiResponse,
): boolean {
  if (!previousAction) return false;
  if (previousAction.step_id && action.step_id) {
    return previousAction.step_id === action.step_id;
  }
  if (
    previousAction.step_order == null ||
    action.step_order == null ||
    previousAction.step_order !== action.step_order
  ) {
    return false;
  }
  if (previousAction.action_order != null && action.action_order != null) {
    return action.action_order > previousAction.action_order;
  }
  return true;
}

// A retried step reuses its step_order, so the diagnostics page's step index is
// the order plus the number of retries seen before the selected action.
function getActionStepIndex(
  actions: Array<ActionsApiResponse> | null,
  selectedAction: ActionsApiResponse,
): number | null {
  const selectedStepOrder = selectedAction.step_order;
  if (selectedStepOrder == null) return null;

  const selectedActionIndex =
    actions?.findIndex(
      (action) => action.action_id === selectedAction.action_id,
    ) ?? -1;
  if (!actions || selectedActionIndex === -1) {
    return selectedStepOrder;
  }

  const seenStepOrders = new Set<number>();
  const previousActionByStepOrder = new Map<number, ActionsApiResponse>();
  let retryOffset = 0;

  for (let index = 0; index <= selectedActionIndex; index += 1) {
    const action = actions[index];
    if (
      !action ||
      action.step_order == null ||
      action.step_order > selectedStepOrder
    ) {
      continue;
    }

    const previousAction =
      previousActionByStepOrder.get(action.step_order) ?? null;
    if (!isSameStepInstance(previousAction, action)) {
      if (seenStepOrders.has(action.step_order)) {
        retryOffset += 1;
      } else {
        seenStepOrders.add(action.step_order);
      }
    }
    previousActionByStepOrder.set(action.step_order, action);
  }

  return selectedStepOrder + retryOffset;
}

function getDiagnosticsPath(
  taskId: string,
  block: WorkflowRunBlock,
  action: ActionsApiResponse | null,
): string {
  const searchParams = new URLSearchParams();
  if (action?.step_id) {
    searchParams.set("step_id", action.step_id);
  }
  const stepIndex = action ? getActionStepIndex(block.actions, action) : null;
  if (stepIndex != null) {
    searchParams.set("step", String(stepIndex));
  }

  const query = searchParams.toString();
  return query
    ? `/tasks/${taskId}/diagnostics?${query}`
    : `/tasks/${taskId}/diagnostics`;
}

export { getDiagnosticsPath };
