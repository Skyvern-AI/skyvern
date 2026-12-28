import { useEffect, useRef } from "react";
import {
  clearDeferredEdits,
  getDeferredEditReplayRevision,
} from "@/hooks/useDeferredLockedEdit";
import {
  selectEditorMutationLocked,
  useWorkflowYamlEditorStore,
} from "@/store/WorkflowYamlEditorStore";
import { canonicalRecoveriesByWorkflow } from "../../ember/EmberChat";

import { useMountEffect } from "@/hooks/useMountEffect";

type WorkflowChangesStore = {
  setHasChanges: (
    hasChanges: boolean,
    options?: { fromEditorMount?: boolean },
  ) => void;
};

type WorkspaceMountInitializationOptions = {
  closeWorkflowPanel: () => void;
  workflowChangesStore: WorkflowChangesStore;
  workflowPermanentId?: string;
};

export function useWorkspaceDeferredEditCleanup(workflowId: string) {
  useEffect(() => {
    return () => {
      // Ember parks recovery in layout cleanup, before this passive cleanup.
      // A remounted recovery may hold a lock or still be waiting for one.
      const state = useWorkflowYamlEditorStore.getState();
      const scalarLockBlocksCleanup =
        (state.editorOwner === null ||
          state.editorOwner.workflowPermanentId === workflowId) &&
        selectEditorMutationLocked(state);
      if (
        !canonicalRecoveriesByWorkflow.has(workflowId) &&
        !state.pendingSaves[workflowId] &&
        !scalarLockBlocksCleanup
      ) {
        clearDeferredEdits(workflowId);
      }
    };
  }, [workflowId]);
}

function useWorkspaceMountInitialization({
  closeWorkflowPanel,
  workflowChangesStore,
  workflowPermanentId,
}: WorkspaceMountInitializationOptions) {
  const replayRevisionAtMount = useRef(
    getDeferredEditReplayRevision(workflowPermanentId),
  );
  useMountEffect(() => {
    // Child layout and passive effects can restore buffered edits before this
    // parent effect runs. Those edits are not part of the saved workflow.
    // An Ember turn parked across navigation can still hold the editor lock;
    // this baseline is not an edit, so the lock must not refuse it.
    workflowChangesStore.setHasChanges(
      getDeferredEditReplayRevision(workflowPermanentId) !==
        replayRevisionAtMount.current,
      { fromEditorMount: true },
    );
    closeWorkflowPanel();
  });
}

export { useWorkspaceMountInitialization };
