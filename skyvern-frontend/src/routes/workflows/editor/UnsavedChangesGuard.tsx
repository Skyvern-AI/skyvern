import { useFeatureFlag } from "@/hooks/useFeatureFlag";
import { WORKFLOW_INTEGRATION_UPDATES_ENABLED_FLAG } from "@/util/featureFlags";
import {
  useWorkflowHasChangesStore,
  type WorkflowSaveData,
} from "@/store/WorkflowHasChangesStore";
import { usePostHog } from "posthog-js/react";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { subscribeToBufferedEdits } from "@/hooks/useDeferredLockedEdit";
import { useShouldNotifyWhenClosingTab } from "@/hooks/useShouldNotifyWhenClosingTab";
import {
  selectSaveLockReason,
  subscribeToYamlDraftChanges,
  useWorkflowYamlEditorStore,
} from "@/store/WorkflowYamlEditorStore";
import { useWorkflowParametersStore } from "@/store/WorkflowParametersStore";
import { useWorkflowTitleStore } from "@/store/WorkflowTitleStore";
import { useWorkflowSnapshotStore } from "@/store/WorkflowSnapshotStore";
import { useEmberActionStore } from "@/store/useEmberActionStore";
import { ReloadIcon } from "@radix-ui/react-icons";
import type { Edge } from "@xyflow/react";
import { useCallback, useEffect, useMemo, useRef } from "react";
import { useDebouncedCallback } from "use-debounce";
import { useBlocker } from "react-router-dom";
import type { WorkflowApiResponse } from "../types/workflowTypes";
import type { AppNode } from "./nodes";
import { useBlockerExit } from "./useBlockerExit";
import { buildWorkflowSaveData } from "./workflowEditorUtils";
import { summarizeWorkflowChanges } from "./workflowChangesSummary";
import { WorkflowChangesList } from "./WorkflowChangesList";

// Max gap between a user gesture and the draft change it caused for that change
// to count as a user edit (vs. post-load materialization like login autofill).
// Biased large so a real edit is never misread as materialization; the cost is
// that an autofill landing within this window of a gesture can still read as a
// phantom (the broad autofill-on-mount case is tracked as a follow-up).
const USER_EDIT_GESTURE_WINDOW_MS = 250;

type Props = {
  nodes: Array<AppNode>;
  edges: Array<Edge>;
  workflow: WorkflowApiResponse;
  embedded: boolean;
  showDoc?: boolean;
  // Resolves to whether the draft was saved.
  onSave: () => Promise<boolean>;
};

// Mount exactly one per editor: Save sends the data of the one that registered
// last, and the router asks only the last blocker.
function UnsavedChangesGuard({
  nodes,
  edges,
  workflow,
  embedded,
  showDoc = false,
  onSave,
}: Props) {
  const postHog = usePostHog();
  const { title, description } = useWorkflowTitleStore();
  const parameters = useWorkflowParametersStore((state) => state.parameters);
  const workflowChangesStore = useWorkflowHasChangesStore();
  const setGetSaveDataRef = useRef(workflowChangesStore.setGetSaveData);
  setGetSaveDataRef.current = workflowChangesStore.setGetSaveData;
  const saveLockReason = useWorkflowYamlEditorStore(selectSaveLockReason);
  const leaveSaveReason =
    workflowChangesStore.saveBlockedReason || saveLockReason;
  useShouldNotifyWhenClosingTab(workflowChangesStore.hasChanges);
  const pendingGoalChanges = useEmberActionStore(
    (state) => state.pendingGoalChanges,
  );
  const blocker = useBlocker(({ currentLocation, nextLocation }) => {
    if (nextLocation.pathname === currentLocation.pathname) {
      return false;
    }
    // A Goal change can be saved without being applied (API writes, or a proposal accepted for
    // another block), so Run has to ask even when nothing is unsaved.
    return (
      workflowChangesStore.hasChanges ||
      (pendingGoalChanges.length > 0 &&
        nextLocation.pathname ===
          `/agents/${workflow.workflow_permanent_id}/run`)
    );
  });
  const blockerExit = useBlockerExit(blocker);
  const unsavedResolutionCapturedRef = useRef(false);

  useEffect(() => {
    if (blocker.state === "blocked") {
      unsavedResolutionCapturedRef.current = false;
    }
  }, [blocker.state]);

  const emailProviderBlocks =
    useFeatureFlag(WORKFLOW_INTEGRATION_UPDATES_ENABLED_FLAG) === true;
  const captureUnsavedResolution = (
    choice: "stay" | "discard" | "save" | "apply_goal",
  ) => {
    if (unsavedResolutionCapturedRef.current) {
      return;
    }
    unsavedResolutionCapturedRef.current = true;
    postHog.capture("builder.unsaved_changes.resolved", {
      org_id: workflow.organization_id,
      workflow_permanent_id: workflow.workflow_permanent_id,
      choice,
    });
  };
  const applyPendingGoalChanges = useEmberActionStore(
    (state) => state.applyPendingGoalChanges,
  );

  // Studio-only: list what changed inside the leave/run unsaved-changes modal.
  // Memoized on the blocked state so it runs once when the modal opens (the
  // canvas is behind the modal and can't be edited). Legacy /edit keeps the
  // modal unchanged (embedded gate).
  const isNavBlocked = blocker.state === "blocked";
  const unsavedChangeSummary = useMemo(() => {
    if (!embedded || !isNavBlocked) {
      return [];
    }
    try {
      const saveData = useWorkflowHasChangesStore.getState().getSaveData();
      const snapshot = useWorkflowSnapshotStore.getState().snapshot;
      return saveData
        ? summarizeWorkflowChanges(saveData, snapshot, emailProviderBlocks)
        : [];
    } catch (error) {
      console.error("Failed to summarize workflow changes", error);
      return [];
    }
  }, [embedded, isNavBlocked, emailProviderBlocks]);

  const constructSaveData = useCallback(
    (): WorkflowSaveData =>
      buildWorkflowSaveData({
        nodes,
        edges,
        parameters,
        title,
        description,
        workflow,
      }),
    [nodes, edges, parameters, title, description, workflow],
  );

  // Studio unsaved-changes baseline: freeze a clean snapshot at the
  // first user interaction after a load/save, so post-load canvas
  // materialization (e.g. a login-block credential autofill, which flips
  // hasChanges without a user gesture) is absorbed into the baseline instead of
  // reading as a user edit. Clear it when the workflow returns to clean, and
  // keep the dot's contentDirty flag in sync with the draft. Studio-only.
  const hasChangesFlag = workflowChangesStore.hasChanges;
  useEffect(() => {
    if (!embedded || hasChangesFlag) {
      return;
    }
    useWorkflowSnapshotStore.getState().clearSnapshot();
  }, [embedded, hasChangesFlag]);

  // Timestamp of the last discrete user gesture. The dirtiness effect below uses
  // it to tell a user edit (change lands within a gesture window) from post-load
  // materialization (a change with no preceding gesture), so autofill after an
  // early interaction is absorbed into the baseline rather than shown as an edit.
  const lastUserGestureAtRef = useRef(0);
  // A held pointer means a drag may be in progress: the graph re-serializes per
  // frame but its content can't change until the drop, so the dirtiness effect
  // skips the per-frame diff while this is set (it settles at pointerup).
  const pointerDownRef = useRef(false);
  useEffect(() => {
    if (!embedded) {
      return;
    }
    const captureBaseline = () => {
      if (useWorkflowSnapshotStore.getState().snapshot === null) {
        useWorkflowSnapshotStore.getState().captureSnapshot();
      }
    };
    const markGesture = () => {
      lastUserGestureAtRef.current = Date.now();
    };
    const onPointerDown = () => {
      pointerDownRef.current = true;
      markGesture();
      captureBaseline();
    };
    const onPointerUp = () => {
      pointerDownRef.current = false;
      markGesture();
    };
    const onKeyDown = (event: KeyboardEvent) => {
      if (showDoc && event.key === "Escape") return;
      markGesture();
      captureBaseline();
    };
    document.addEventListener("pointerdown", onPointerDown, true);
    document.addEventListener("pointerup", onPointerUp, true);
    document.addEventListener("pointercancel", onPointerUp, true);
    document.addEventListener("keydown", onKeyDown, true);
    const unsubscribeBufferedEdits = subscribeToBufferedEdits(markGesture);
    return () => {
      document.removeEventListener("pointerdown", onPointerDown, true);
      document.removeEventListener("pointerup", onPointerUp, true);
      document.removeEventListener("pointercancel", onPointerUp, true);
      document.removeEventListener("keydown", onKeyDown, true);
      unsubscribeBufferedEdits();
    };
  }, [embedded, showDoc]);

  // Must run before the dirtiness effect below, which reads getSaveData: on a
  // remount (e.g. leaving Version history) it would otherwise diff the old draft.
  useEffect(() => {
    setGetSaveDataRef.current(constructSaveData, nodes);
  }, [constructSaveData, nodes]);

  // Debounced for user edits: constructSaveData changes per-frame during a node
  // drag, and recomputing dirtiness serializes the whole graph — coalesce to
  // once the draft settles (the dot updating a moment late is imperceptible).
  // Flushed on exit, or the guard that takes over would absorb the edit.
  const scheduleUserDirtyRefresh = useDebouncedCallback(
    () => {
      useWorkflowSnapshotStore.getState().noteDraftChange(true);
    },
    200,
    { flushOnExit: true },
  );
  useEffect(() => {
    if (!embedded) {
      return;
    }
    const userDriven =
      Date.now() - lastUserGestureAtRef.current <= USER_EDIT_GESTURE_WINDOW_MS;
    if (userDriven) {
      scheduleUserDirtyRefresh();
    } else if (!pointerDownRef.current) {
      // Post-load materialization (e.g. login autofill) is a one-off — resolve
      // it promptly so the baseline absorbs it before the dot or the summary can
      // flash a phantom edit. Skipped while a pointer is held so a long node
      // drag doesn't re-serialize the whole graph every frame; a drag settles at
      // pointerup, where the drop's constructSaveData change re-runs this.
      useWorkflowSnapshotStore.getState().noteDraftChange(false);
    }
  }, [embedded, constructSaveData, scheduleUserDirtyRefresh]);
  // A Code-editor edit changes only the YAML draft, so constructSaveData is
  // unchanged and the effect above never fires for it. The editor's keystrokes
  // also don't reach the canvas gesture window that effect classifies on, and
  // the draft only ever changes via user typing — so refresh as a user edit
  // directly. Routing through that classification would read the edit as
  // materialization and absorb it into the baseline, leaving the dot dark.
  useEffect(() => {
    if (!embedded) {
      return;
    }
    return subscribeToYamlDraftChanges(scheduleUserDirtyRefresh);
  }, [embedded, scheduleUserDirtyRefresh]);

  return (
    <Dialog
      open={blocker.state === "blocked"}
      onOpenChange={(open) => {
        if (!open) {
          captureUnsavedResolution("stay");
          blockerExit.reset();
        }
      }}
    >
      <DialogContent>
        <DialogHeader>
          <DialogTitle>
            {pendingGoalChanges.length === 0
              ? "Unsaved Changes"
              : pendingGoalChanges.length === 1
                ? "New Goal not applied"
                : "New Goals not applied"}
          </DialogTitle>
          <DialogDescription>
            {pendingGoalChanges.length > 0
              ? `${pendingGoalChanges
                  .map((change) => `“${change.label}”`)
                  .join(", ")} ${
                  pendingGoalChanges.length === 1
                    ? "has a new Goal it doesn't follow yet. Apply it"
                    : "have new Goals they don't follow yet. Apply them"
                } first, or continue with the last saved version.`
              : leaveSaveReason ||
                "Your workflow has unsaved changes. Do you want to save them before leaving?"}
          </DialogDescription>
        </DialogHeader>
        <WorkflowChangesList changes={unsavedChangeSummary} />
        <DialogFooter>
          <Button
            variant="secondary"
            onClick={() => {
              captureUnsavedResolution("discard");
              useWorkflowTitleStore
                .getState()
                .clearEmberMetadata(workflow.workflow_permanent_id);
              blockerExit.proceed();
            }}
          >
            Continue without saving
          </Button>
          {pendingGoalChanges.length > 0 ? (
            <Button
              onClick={() => {
                captureUnsavedResolution("apply_goal");
                blockerExit.reset();
                applyPendingGoalChanges();
              }}
            >
              {pendingGoalChanges.length === 1
                ? "Apply new Goal"
                : "Apply new Goals"}
            </Button>
          ) : (
            <Button
              onClick={() => {
                onSave().then((ok) => {
                  if (ok) {
                    captureUnsavedResolution("save");
                    blockerExit.proceed();
                  }
                });
              }}
              disabled={
                workflowChangesStore.saveIsPending || Boolean(leaveSaveReason)
              }
            >
              {workflowChangesStore.saveIsPending && (
                <ReloadIcon className="mr-2 h-4 w-4 animate-spin" />
              )}
              Save changes
            </Button>
          )}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

export { UnsavedChangesGuard };
