import { useCallback, useLayoutEffect } from "react";
import {
  deferredEdits,
  recordDeferredEditReplay,
} from "@/hooks/useDeferredLockedEdit";
import { useWorkflowPermanentId } from "@/routes/workflows/WorkflowPermanentIdContext";
import { useWorkflowHasChangesStore } from "@/store/WorkflowHasChangesStore";
import { useWorkflowTitleStore } from "@/store/WorkflowTitleStore";
import {
  isEditorMutationLocked,
  selectEditorMutationLocked,
  useWorkflowYamlEditorStore,
} from "@/store/WorkflowYamlEditorStore";

/** The agent's description as the user edits it: held while the editor is locked (a save or an Ember change), replayed once it unlocks. */
function useDeferredDescriptionEdit() {
  const mutationLocked = useWorkflowYamlEditorStore(selectEditorMutationLocked);
  const workflowPermanentId = useWorkflowPermanentId();
  const deferKey = `${workflowPermanentId}:description`;

  const onDescriptionChange = useCallback(
    (description: string | null) => {
      const titles = useWorkflowTitleStore.getState();
      if (isEditorMutationLocked()) {
        deferredEdits.set(deferKey, {
          value: description ?? "",
          propValue: titles.description ?? "",
          propChanged: false,
        });
        return;
      }
      deferredEdits.delete(deferKey);
      titles.setDescriptionFromUser(description);
      useWorkflowHasChangesStore.getState().setHasChanges(true);
    },
    [deferKey],
  );

  useLayoutEffect(() => {
    if (isEditorMutationLocked()) return;
    const pending = deferredEdits.get(deferKey);
    deferredEdits.delete(deferKey);
    // A description the commit itself changed wins over the held edit.
    if (
      pending &&
      (useWorkflowTitleStore.getState().description ?? "") === pending.propValue
    ) {
      recordDeferredEditReplay(workflowPermanentId);
      onDescriptionChange(pending.value || null);
    }
  }, [deferKey, mutationLocked, onDescriptionChange, workflowPermanentId]);

  return { mutationLocked, onDescriptionChange };
}

export { useDeferredDescriptionEdit };
