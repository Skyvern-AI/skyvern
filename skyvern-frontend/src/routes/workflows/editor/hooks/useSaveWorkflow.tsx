import { useActiveOrgId } from "@/store/ActiveOrgContext";
import { useFeatureFlag } from "@/hooks/useFeatureFlag";
import { WORKFLOW_INTEGRATION_UPDATES_ENABLED_FLAG } from "@/util/featureFlags";
import { useReactFlow } from "@xyflow/react";
import { useCallback } from "react";

import { toast } from "@/components/ui/use-toast";
import { flushBufferedEditorEdits } from "@/hooks/useDeferredLockedEdit";
import {
  SaveRefusedError,
  SaveStaleError,
  useWorkflowHasChangesStore,
  useWorkflowSave,
} from "@/store/WorkflowHasChangesStore";
import {
  selectEditorMutationLocked,
  SAVE_STALE_MESSAGE,
  commitYamlDraft,
  useWorkflowYamlEditorStore,
} from "@/store/WorkflowYamlEditorStore";
import type { WorkflowApiResponse } from "../../types/workflowTypes";
import { getWorkflowErrors } from "../workflowEditorUtils";
import type { AppNode } from "../nodes";
import { useRequiredAttemptStore } from "../nodes/useRequiredAttemptStore";

export class SaveFailedError extends Error {
  constructor() {
    super("The workflow was not saved.");
    this.name = "SaveFailedError";
  }
}

// Gives back the agent as the server has saved it. After a save of the open YAML draft it gives nothing.
export function useSaveWorkflow(): () => Promise<WorkflowApiResponse | void> {
  const reactFlow = useReactFlow<AppNode>();
  const activeOrgId = useActiveOrgId();
  const integrationUpdatesEnabled =
    useFeatureFlag(WORKFLOW_INTEGRATION_UPDATES_ENABLED_FLAG) === true;
  const saveWorkflow = useWorkflowSave({ status: "published" });

  return useCallback(async () => {
    useRequiredAttemptStore.getState().attempt();
    const changes = useWorkflowHasChangesStore.getState();
    const codeCacheDeletionApproved = changes.saidOkToCodeCacheDeletion;
    changes.setSaidOkToCodeCacheDeletion(false);
    // While the YAML editor is open, saving persists the parsed draft directly
    // rather than the stale pre-edit canvas — committing applies the graph via
    // async setNodes, so a graph-based save here would race it.
    if (useWorkflowYamlEditorStore.getState().active) {
      if (!(await commitYamlDraft(true, codeCacheDeletionApproved))) {
        const state = useWorkflowYamlEditorStore.getState();
        if (state.error === SAVE_STALE_MESSAGE) throw new SaveStaleError();
        if (selectEditorMutationLocked(state)) {
          const error = new SaveRefusedError(state.error ?? undefined);
          toast({ title: error.message, variant: "destructive" });
          throw error;
        }
        throw new SaveFailedError();
      }
      return;
    }

    useWorkflowYamlEditorStore.getState().flushDraft?.();
    flushBufferedEditorEdits();
    // React Flow has no nodes while two versions are compared.
    const nodes = reactFlow.getNodes();
    const errors = getWorkflowErrors(
      nodes.length > 0
        ? nodes
        : useWorkflowHasChangesStore.getState().draftNodes,
      activeOrgId,
      integrationUpdatesEnabled,
    );
    if (errors.length > 0) {
      toast({
        title: "Encountered error while trying to save workflow:",
        description: (
          <div className="space-y-2">
            {errors.map((error) => (
              <p key={error}>{error}</p>
            ))}
          </div>
        ),
        variant: "destructive",
      });
      throw new SaveFailedError();
    }

    const saved = await saveWorkflow.mutateAsync({ codeCacheDeletionApproved });
    return saved?.data;
  }, [activeOrgId, integrationUpdatesEnabled, reactFlow, saveWorkflow]);
}

export async function confirmCodeCacheDeletion(
  onSave: () => Promise<unknown>,
): Promise<boolean> {
  const changes = useWorkflowHasChangesStore.getState();
  changes.setSaidOkToCodeCacheDeletion(true);
  try {
    await onSave();
    changes.setShowConfirmCodeCacheDeletion(false);
    return true;
  } catch (error) {
    if (error instanceof SaveRefusedError || error instanceof SaveStaleError) {
      changes.setShowConfirmCodeCacheDeletion(false);
    }
    return false;
  }
}
