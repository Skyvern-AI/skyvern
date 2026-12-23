import { useFeatureFlag } from "@/hooks/useFeatureFlag";
import { WORKFLOW_INTEGRATION_UPDATES_ENABLED_FLAG } from "@/util/featureFlags";
import { useRequiredAttemptStore } from "../editor/nodes/useRequiredAttemptStore";
import { useStudioBrowserStore } from "@/store/useStudioBrowserStore";
import { paneLabel } from "./paneMeta";
import { WorkflowFindingsButton } from "@/components/WorkflowFindingsSlot";
import {
  SaveRefusedError,
  SaveStaleError,
  useWorkflowHasChangesStore,
} from "@/store/WorkflowHasChangesStore";
import { claimRunCompletionNotice } from "@/routes/workflows/workflowRun/runCompletionNotices";
import {
  runIsCancellable,
  runIsLogicallyFinal,
} from "@/routes/workflows/workflowRun/runRetryState";
import {
  type ReactNode,
  type RefObject,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { AxiosError } from "axios";
import {
  CalendarIcon,
  InputIcon,
  Pencil1Icon,
  PlayIcon,
  ReloadIcon,
  StopIcon,
} from "@radix-ui/react-icons";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { Link, useNavigate, useSearchParams } from "react-router-dom";
import { usePostHog } from "posthog-js/react";
import { useWorkflowPermanentId } from "@/routes/workflows/WorkflowPermanentIdContext";

import { getClient } from "@/api/AxiosClient";
import { SaveIcon } from "@/components/icons/SaveIcon";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogClose,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog";
import {
  DropdownMenuItem,
  DropdownMenuSeparator,
} from "@/components/ui/dropdown-menu";
import { toast } from "@/components/ui/use-toast";
import { useCredentialGetter } from "@/hooks/useCredentialGetter";
import { useWorkflowPanelStore } from "@/store/WorkflowPanelStore";
import { useWorkflowParametersStore } from "@/store/WorkflowParametersStore";
import { useWorkflowSnapshotStore } from "@/store/WorkflowSnapshotStore";
import { useWorkflowTitleStore } from "@/store/WorkflowTitleStore";
import {
  getWorkflowLockMessage,
  selectEditorMutationLocked,
  selectSaveLockReason,
  useWorkflowYamlEditorStore,
} from "@/store/WorkflowYamlEditorStore";

import { basicLocalTimeFormat, basicTimeFormat } from "@/util/timeFormat";
import { cn } from "@/util/utils";

import { EditableNodeTitle } from "../editor/nodes/components/EditableNodeTitle";
import { EditorOverflowMenu } from "../editor/header/EditorOverflowMenu";
import { InputsCountBadge } from "../editor/WorkflowInputs";
import { EditTemplateButton } from "../editor/EditTemplateButton";
import { MakeACopyButton } from "../editor/MakeACopyButton";
import { WorkflowChangesList } from "../editor/WorkflowChangesList";
import { unchangedSaveAction } from "../editor/unchangedSaveAction";
import {
  isDraftDirty,
  summarizeWorkflowChanges,
} from "../editor/workflowChangesSummary";
import { useSaveWorkflow } from "../editor/hooks/useSaveWorkflow";
import { PendingGoalChangesDialog } from "../editor/PendingGoalChangesDialog";
import { useEmberActionStore } from "@/store/useEmberActionStore";
import { useEmberProposalStore } from "@/store/EmberProposalStore";
import { usePageSlots } from "@/store/PageSlots";
import { useToggleHistoryPanel } from "../editor/hooks/useToggleHistoryPanel";
import { getRunBlockingTooltipText } from "../editor/runValidation/runBlockingCopy";
import { useRunValidationStore } from "../editor/runValidation/useRunValidationStore";
import { useDeferredTitleEdit } from "../hooks/useDeferredTitleEdit";
import { useIsGlobalWorkflow } from "../hooks/useIsGlobalWorkflow";
import { useWorkflowRunWithWorkflowQuery } from "../hooks/useWorkflowRunWithWorkflowQuery";
import { getRerunNavigationState } from "../utils";
import { ControlTooltip } from "./ControlTooltip";
import { PaneHeaderDivider } from "./PaneHeaderDivider";
import { useStudioNarrow } from "./useStudioNarrow";
import { type PaneLabelStep, StudioPaneToggles } from "./StudioPaneToggles";
import { isAuthoringLayout } from "./panes";
import { useStudioPanes } from "./useStudioPanes";
import { useStudioRunId } from "./useStudioRunId";
import { useStudioWorkflowDeletedAt } from "./StudioShellContext";
import {
  DOC_CONFIRM_SAVE_EVENT,
  DOC_RUN_AGENT_EVENT,
  DOC_SHOW_PROBLEMS_EVENT,
  type DocReturnPoint,
  type DocShowProblemsDetail,
  captureReturnPoint,
  resolveReturnPoint,
} from "../editor/doc/docKeys";
import {
  type DocRunCheckProblem,
  useDocRunCheckStore,
} from "../editor/doc/docRunCheckStore";
import { useDocOnScreen } from "../editor/doc/useDocOnScreen";

// Mounted while the name's tooltip is open. A cut name shows whole in it.
function NameTip({
  title,
  nameRef,
}: {
  title: string;
  nameRef?: RefObject<HTMLAnchorElement>;
}) {
  const [cut, setCut] = useState(false);
  useLayoutEffect(() => {
    const name = nameRef?.current;
    if (!name) return;
    const measure = () => setCut(name.scrollWidth > name.clientWidth);
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(name);
    return () => observer.disconnect();
  }, [title, nameRef]);
  return cut ? (
    <span className="block max-w-xs break-words">{title}</span>
  ) : (
    "View past runs"
  );
}

export function TitleSection({
  editable = true,
  nameRef,
}: {
  editable?: boolean;
  nameRef?: RefObject<HTMLAnchorElement>;
}) {
  const title = useWorkflowTitleStore((state) => state.title);
  const { mutationLocked, onTitleChange } = useDeferredTitleEdit();
  const lockReason = useWorkflowYamlEditorStore((state) =>
    selectEditorMutationLocked(state) ? getWorkflowLockMessage(state) : null,
  );
  const workflowPermanentId = useWorkflowPermanentId();
  const canEdit = editable && !mutationLocked;
  return (
    <div className="flex min-w-0 items-center gap-1">
      <EditableNodeTitle
        editable={canEdit}
        mutationLocked={mutationLocked}
        value={title}
        onChange={onTitleChange}
        inputClassName="px-2 text-base"
        renderIdle={({ startEditing }) => (
          <>
            {/* min-w-0 shrink overrides ControlTooltip's default shrink-0 (cn/twMerge
                drops shrink-0) so the wrapper stays shrinkable and the Link truncates. */}
            <ControlTooltip
              content={<NameTip title={title} nameRef={nameRef} />}
              wrapperClassName="min-w-0 shrink"
            >
              <Link
                ref={nameRef}
                to={`/agents/${workflowPermanentId}/runs`}
                className="min-w-0 truncate px-2 text-base hover:text-blue-700 hover:underline hover:underline-offset-2 dark:hover:text-blue-400"
              >
                {title}
              </Link>
            </ControlTooltip>
            {editable && (
              <ControlTooltip
                content="Click to edit title"
                reason={lockReason}
                blocked={mutationLocked}
              >
                <button
                  type="button"
                  onClick={startEditing}
                  disabled={mutationLocked}
                  aria-label="Click to edit title"
                  className="shrink-0 rounded p-1.5 text-muted-foreground transition-colors hover:bg-slate-500/20 hover:text-tertiary-foreground disabled:pointer-events-none disabled:opacity-50"
                >
                  <Pencil1Icon className="h-4 w-4" />
                </button>
              </ControlTooltip>
            )}
          </>
        )}
      />
    </div>
  );
}

export function SaveButton() {
  const emailProviderBlocks =
    useFeatureFlag(WORKFLOW_INTEGRATION_UPDATES_ENABLED_FLAG) === true;
  const saveButtonRef = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    const confirmFromDoc = () => saveButtonRef.current?.click();
    window.addEventListener(DOC_CONFIRM_SAVE_EVENT, confirmFromDoc);
    return () =>
      window.removeEventListener(DOC_CONFIRM_SAVE_EVENT, confirmFromDoc);
  }, []);
  const saving = useWorkflowHasChangesStore((s) => s.saveIsPending);
  const saveBlockedReason = useWorkflowHasChangesStore(
    (s) => s.saveBlockedReason,
  );
  const getSaveData = useWorkflowHasChangesStore((s) => s.getSaveData);
  // contentDirty reflects real user edits vs the clean baseline snapshot, so
  // post-load canvas materialization (login autofill) doesn't light the dot.
  // It's debounced, so the click handler recomputes dirtiness synchronously
  // instead of gating on it (see onClick).
  const contentDirty = useWorkflowSnapshotStore((s) => s.contentDirty);
  const snapshot = useWorkflowSnapshotStore((s) => s.snapshot);
  const saveLockReason = useWorkflowYamlEditorStore(selectSaveLockReason);
  const proposalPending = useEmberProposalStore((s) => s.proposal !== null);
  const saveUnavailable = saveLockReason !== null || proposalPending;
  const saveUnavailableReason = proposalPending
    ? "Resolve the Ember proposal before saving."
    : saveLockReason;
  const onSave = useSaveWorkflow();
  const [confirmOpen, setConfirmOpen] = useState(false);
  const [otherSaverConfirm, setOtherSaverConfirm] = useState(false);
  const pendingGoalChangeCount = useEmberActionStore(
    (state) => state.pendingGoalChanges.length,
  );
  const [goalDialogOpen, setGoalDialogOpen] = useState(false);
  const saveOrConfirm = () => {
    if (useEmberProposalStore.getState().proposal) return;
    // Recompute dirtiness synchronously from the same source as the
    // summary (incl. the YAML draft). contentDirty is debounced and
    // canvas-only, so gating the confirmation on it would skip it for a
    // YAML edit or an edit-then-save inside the debounce window.
    // Read the stores, not this render's values: the Goal dialog undoes and saves in one click.
    let dirty = false;
    let unchangedAction: ReturnType<typeof unchangedSaveAction> = "none";
    try {
      const saveData = useWorkflowHasChangesStore.getState().getSaveData();
      const workflow = saveData?.workflow;
      const baseVersion = workflow
        ? useWorkflowHasChangesStore.getState().baseVersions[
            workflow.workflow_permanent_id
          ]
        : undefined;
      unchangedAction = unchangedSaveAction(workflow, baseVersion);
      dirty = saveData
        ? isDraftDirty(saveData, useWorkflowSnapshotStore.getState().snapshot)
        : false;
    } catch (error) {
      console.error("Failed to check workflow changes", error);
      unchangedAction = "none";
    }
    // onSave rejects on a failed save (already toasted by its onError);
    // swallow so it isn't an unhandled rejection.
    // A hold means the baseline itself may be stale, so even a draft that matches it
    // goes through the confirmation rather than saving straight over the newer change.
    // An unchanged save can record the current person as the saver.
    if (dirty || saveBlockedReason) {
      setOtherSaverConfirm(false);
      setConfirmOpen(true);
    } else if (unchangedAction === "confirm") {
      setOtherSaverConfirm(true);
      setConfirmOpen(true);
    } else if (
      useWorkflowHasChangesStore.getState().hasChanges ||
      unchangedAction === "save"
    ) {
      void onSave().catch((error: unknown) => {
        if (
          error instanceof SaveRefusedError ||
          error instanceof SaveStaleError
        ) {
          setConfirmOpen(false);
        }
      });
    }
  };

  // Compute once when the confirm dialog opens; the canvas is behind the modal
  // and can't be edited while it's up, so the summary stays valid.
  const changes = useMemo(() => {
    if (!confirmOpen) {
      return [];
    }
    try {
      const saveData = getSaveData();
      return saveData
        ? summarizeWorkflowChanges(saveData, snapshot, emailProviderBlocks)
        : [];
    } catch (error) {
      console.error("Failed to summarize workflow changes", error);
      return [];
    }
  }, [confirmOpen, getSaveData, snapshot, emailProviderBlocks]);

  return (
    <>
      <ControlTooltip
        content="Save workflow"
        reason={saveBlockedReason ?? saveUnavailableReason}
        blocked={saveUnavailable}
      >
        <Button
          ref={saveButtonRef}
          variant="ghost"
          size="icon"
          className="relative h-8 w-8 text-muted-foreground disabled:pointer-events-none"
          disabled={saveUnavailable}
          onClick={() => {
            useRequiredAttemptStore.getState().attempt();
            if (pendingGoalChangeCount > 0) {
              setGoalDialogOpen(true);
              return;
            }
            saveOrConfirm();
          }}
          aria-label={
            saveBlockedReason
              ? "Save workflow (paused)"
              : contentDirty
                ? "Save workflow (unsaved changes)"
                : "Save workflow"
          }
        >
          {saving ? (
            <ReloadIcon className="size-4 animate-spin" />
          ) : (
            <SaveIcon className="size-4" />
          )}
          {contentDirty && !saving && (
            <span
              aria-hidden
              className="absolute -right-0.5 -top-0.5 size-1.5 rounded-full bg-primary"
            />
          )}
        </Button>
      </ControlTooltip>
      <PendingGoalChangesDialog
        open={goalDialogOpen}
        onOpenChange={setGoalDialogOpen}
        onSave={saveOrConfirm}
      />
      <Dialog open={confirmOpen} onOpenChange={setConfirmOpen}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>
              {saveBlockedReason
                ? "Save is paused"
                : otherSaverConfirm
                  ? "Save without changes?"
                  : "Saving Changes"}
            </DialogTitle>
            <DialogDescription>
              {saveBlockedReason ||
                (otherSaverConfirm
                  ? "Another person saved this workflow last. If you save it, their scheduled and triggered runs of this workflow will fail at connected-account steps until they save it again. Save only if this workflow should run for you."
                  : "The changes below are going to be saved:")}
            </DialogDescription>
          </DialogHeader>
          <WorkflowChangesList changes={changes} />
          <DialogFooter>
            <DialogClose asChild>
              <Button variant="secondary">Cancel</Button>
            </DialogClose>
            {saveBlockedReason ? (
              <Button onClick={() => window.location.reload()}>
                Reload and discard my edits
              </Button>
            ) : (
              <Button
                disabled={saving || saveUnavailable}
                onClick={() => {
                  if (useEmberProposalStore.getState().proposal) return;
                  // Close only on success; a failed save (already toasted by
                  // onSave's onError) keeps the list open for retry, so swallow
                  // the rejection rather than leaving it unhandled.
                  void onSave()
                    .then(() => {
                      if (!useWorkflowHasChangesStore.getState().hasChanges) {
                        setConfirmOpen(false);
                      }
                    })
                    .catch((error: unknown) => {
                      if (
                        error instanceof SaveRefusedError ||
                        error instanceof SaveStaleError
                      ) {
                        setConfirmOpen(false);
                      }
                    });
                }}
              >
                {saving && <ReloadIcon className="mr-2 size-4 animate-spin" />}
                {otherSaverConfirm ? "Save" : "Save changes"}
              </Button>
            )}
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </>
  );
}

function PanelToggle({
  content,
  label,
  icon,
}: {
  content: "parameters" | "schedules";
  label: string;
  icon: ReactNode;
}) {
  const state = useWorkflowPanelStore((s) => s.workflowPanelState);
  const setState = useWorkflowPanelStore((s) => s.setWorkflowPanelState);
  const close = useWorkflowPanelStore((s) => s.closeWorkflowPanel);
  const isOpen = state.active && state.content === content;
  // Folded into the More actions menu at phone width (PhoneTopBarItems).
  const narrow = useStudioNarrow();
  if (narrow) return null;
  return (
    <ControlTooltip content={label}>
      <Button
        variant="ghost"
        size="icon"
        aria-pressed={isOpen}
        className={cn(
          "h-8 w-8 text-muted-foreground",
          isOpen && "bg-accent text-accent-foreground hover:bg-accent/80",
        )}
        onClick={() => (isOpen ? close() : setState({ active: true, content }))}
        aria-label={label}
      >
        {icon}
      </Button>
    </ControlTooltip>
  );
}

/**
 * Inputs read as chrome next to the run CTA — a borderless, muted text label in
 * a row of icon buttons — so nobody found it (SKY-14866). It is a peer of Run
 * now: bordered, icon-led, and carrying the count, so the bar says whether the
 * agent takes any inputs at all. Tooltipped despite the visible label, because
 * "Inputs" names the control but not the concept.
 */
export function InputsToggle() {
  const state = useWorkflowPanelStore((s) => s.workflowPanelState);
  const close = useWorkflowPanelStore((s) => s.closeWorkflowPanel);
  const setState = useWorkflowPanelStore((s) => s.setWorkflowPanelState);
  const count = useWorkflowParametersStore((s) => s.parameters.length);
  const isOpen = state.active && state.content === "parameters";
  const narrow = useStudioNarrow();
  if (narrow) return null;
  return (
    <ControlTooltip content="Placeholder values you can link in any block, and fill in before each run">
      <Button
        variant="outline"
        aria-pressed={isOpen}
        className={cn(
          "h-8 gap-1.5 px-3 text-xs",
          isOpen && "bg-accent text-accent-foreground hover:bg-accent/80",
        )}
        onClick={() =>
          isOpen ? close() : setState({ active: true, content: "parameters" })
        }
        aria-label={count > 0 ? `Inputs (${count})` : "Inputs"}
      >
        <InputIcon className="size-3.5" aria-hidden />
        Inputs
        <InputsCountBadge count={count} />
      </Button>
    </ControlTooltip>
  );
}

// The top bar's secondary controls as More actions items at phone width, so
// the title and Run keep their room.
function PhoneTopBarItems() {
  const narrow = useStudioNarrow();
  const setState = useWorkflowPanelStore((s) => s.setWorkflowPanelState);
  const count = useWorkflowParametersStore((s) => s.parameters.length);
  if (!narrow) return null;
  return (
    <>
      <DropdownMenuItem
        onSelect={() => setState({ active: true, content: "parameters" })}
      >
        <InputIcon className="mr-2 size-4" aria-hidden />
        Inputs
        {count > 0 ? (
          <span className="ml-auto pl-3 text-xs text-muted-foreground">
            {count}
          </span>
        ) : null}
      </DropdownMenuItem>
      <DropdownMenuItem
        onSelect={() => setState({ active: true, content: "schedules" })}
      >
        <CalendarIcon className="mr-2 size-4" aria-hidden />
        Schedule
      </DropdownMenuItem>
      <DropdownMenuSeparator />
    </>
  );
}

const NO_DOC_PROBLEMS: DocRunCheckProblem[] = [];

const NO_BLOCKS_RUN_TOOLTIP =
  "Add a block or ask Ember to build the agent before running";

// stopOnly: global (read-only) workflows can't start runs from the studio, but
// runs started elsewhere (e.g. the recipe pages run templates in place) still
// land here and must be stoppable — render Stop when active, nothing otherwise.
export function RunStopButton({ stopOnly = false }: { stopOnly?: boolean }) {
  const navigate = useNavigate();
  const workflowPermanentId = useWorkflowPermanentId();
  const runId = useStudioRunId();
  const [searchParams] = useSearchParams();
  const queryClient = useQueryClient();
  const postHog = usePostHog();
  const credentialGetter = useCredentialGetter();
  const blockingBlocks = useRunValidationStore((s) => s.blockingBlocks);
  const hasBlockingBlocks = blockingBlocks.length > 0;
  const {
    data: retainedRun,
    isError: statusUnavailable,
    isPlaceholderData,
  } = useWorkflowRunWithWorkflowQuery({ workflowRunId: runId });
  // The hook withholds another run's payload, but not one retained across an org
  // switch — that changes the query key while the run id stays the same.
  const workflowRun = isPlaceholderData ? undefined : retainedRun;
  const activeRunId = workflowRun?.workflow_run_id;
  const running =
    !statusUnavailable && Boolean(workflowRun && runIsCancellable(workflowRun));
  // ?bl= marks the URL run as a block run; a full run can start alongside it
  // (they execute concurrently), so Run stays available next to Stop.
  const isBlockRun = searchParams.has("bl");
  const blockRunPaneName = paneLabel(
    "browser",
    useStudioBrowserStore((s) => s.showsComputer),
  );
  // Follows the editor's live (unsaved) canvas. With no editor mounted it is null,
  // leaving the check to the run form.
  const hasNoBlocks = useWorkflowHasChangesStore(
    (s) => s.editorHasBlocks === false,
  );
  const runBlocked = hasNoBlocks || hasBlockingBlocks;
  const runBlockedReason = hasBlockingBlocks
    ? getRunBlockingTooltipText(blockingBlocks)
    : hasNoBlocks
      ? NO_BLOCKS_RUN_TOOLTIP
      : "Run workflow";
  const rerunEligible = Boolean(
    workflowRun &&
    runIsLogicallyFinal(workflowRun) &&
    workflowRun.task_v2 === null &&
    !isBlockRun &&
    !workflowRun.workflow?.deleted_at,
  );

  const cancelRun = useMutation({
    mutationKey: ["cancelRun"],
    mutationFn: async () => {
      const client = await getClient(credentialGetter);
      return client
        .post(`/workflows/runs/${activeRunId}/cancel`)
        .then((response) => response.data);
    },
    onSuccess: () => {
      if (!isBlockRun) {
        postHog.capture("studio.run.cancelled", {
          org_id: workflowRun?.workflow?.organization_id,
          workflow_permanent_id: workflowPermanentId,
        });
      }
      queryClient.invalidateQueries({ queryKey: ["workflowRun", activeRunId] });
      queryClient.invalidateQueries({ queryKey: ["workflowRuns"] });
      if (activeRunId) {
        claimRunCompletionNotice(activeRunId, () => {
          toast({
            variant: "success",
            title: "Run canceled",
            description: "The agent run has been canceled.",
          });
        });
      }
    },
    onError: (error: AxiosError) => {
      toast({
        variant: "destructive",
        title: "Failed to cancel run",
        description: error.message,
      });
    },
  });

  // ?panes= rides through the run form so the post-start navigate restores
  // this exact layout (plus the run surfaces appended) instead of remapping.
  const startFullRun = () => {
    const path = `/agents/${workflowPermanentId}/run`;
    if (rerunEligible && workflowRun) {
      navigate(path, { state: getRerunNavigationState(workflowRun) });
      return;
    }
    navigate(path);
  };
  // The Doc's problems count only while the Doc is what the Editor pane shows.
  const docOnScreen = useDocOnScreen();
  const editorOpen = useStudioPanes().panes.includes("editor");
  const docCritical = useDocRunCheckStore((s) => s.critical);
  const critical = docOnScreen && editorOpen ? docCritical : NO_DOC_PROBLEMS;
  // What was true at the click: a check landing while the dialog is open does not change it.
  const [problemsAsked, setProblemsAsked] = useState<DocProblemsAsked | null>(
    null,
  );
  const runButton = useRef<HTMLButtonElement>(null);
  const requestFullRun = () => {
    useRequiredAttemptStore.getState().attempt();
    if (critical.length > 0) {
      const active = document.activeElement;
      // Asked from the "Start a full run?" question, which closes as this one opens: focus goes back to Run.
      setProblemsAsked({
        problems: critical,
        returnPoint: captureReturnPoint(
          active instanceof HTMLElement && !active.closest('[role="dialog"]')
            ? active
            : runButton.current,
        ),
      });
      return;
    }
    startFullRun();
  };
  const [fullRunConfirmOpen, setFullRunConfirmOpen] = useState(false);
  const blockRunActive = running && Boolean(activeRunId) && isBlockRun;
  // The dialogs are rendered by the run state's branch below; a dialog left open when the branch
  // changes (a block run ends) must not come back open with the next run.
  const runBranch = !(running && activeRunId)
    ? "idle"
    : isBlockRun
      ? "block"
      : "full";
  useEffect(() => {
    setFullRunConfirmOpen(false);
    setProblemsAsked(null);
  }, [runBranch]);
  // Shift+Enter on a Doc line presses whichever Run is visible.
  const startFromDoc = useRef<(() => void) | null>(null);
  startFromDoc.current = runBlocked
    ? null
    : blockRunActive
      ? () => setFullRunConfirmOpen(true)
      : running
        ? null
        : requestFullRun;
  const problemsDialog = (
    <DocProblemsRunDialog
      asked={problemsAsked}
      runButton={runButton}
      onClose={() => setProblemsAsked(null)}
      onRunAnyway={startFullRun}
    />
  );
  useEffect(() => {
    if (stopOnly) return;
    const start = () => startFromDoc.current?.();
    window.addEventListener(DOC_RUN_AGENT_EVENT, start);
    return () => window.removeEventListener(DOC_RUN_AGENT_EVENT, start);
  }, [stopOnly]);

  if (running && activeRunId) {
    const stopDialog = (
      <Dialog>
        <DialogTrigger asChild>
          <Button
            variant="destructive"
            size="default"
            className="h-8 px-3"
            disabled={cancelRun.isPending}
          >
            {cancelRun.isPending ? (
              <ReloadIcon className="mr-2 size-4 animate-spin" />
            ) : (
              <StopIcon className="mr-2 size-4" />
            )}
            Stop
          </Button>
        </DialogTrigger>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>Stop this run?</DialogTitle>
            <DialogDescription>
              The agent will stop where it is. You can rerun the workflow at any
              time.
            </DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <DialogClose asChild>
              <Button variant="secondary">Keep running</Button>
            </DialogClose>
            <DialogClose asChild>
              <Button variant="destructive" onClick={() => cancelRun.mutate()}>
                Stop run
              </Button>
            </DialogClose>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    );
    if (stopOnly || !isBlockRun) {
      return stopDialog;
    }
    return (
      <>
        {stopDialog}
        <Dialog open={fullRunConfirmOpen} onOpenChange={setFullRunConfirmOpen}>
          <ControlTooltip content={runBlockedReason} blocked={runBlocked}>
            <DialogTrigger asChild>
              <Button
                ref={runButton}
                size="default"
                className="h-8 border border-transparent px-3 disabled:pointer-events-none"
                disabled={runBlocked}
              >
                <PlayIcon className="mr-2 size-4" /> Run
              </Button>
            </DialogTrigger>
          </ControlTooltip>
          <DialogContent>
            <DialogHeader>
              <DialogTitle>Start a full run?</DialogTitle>
              <DialogDescription>
                A block run is still executing. It will keep running — you can
                watch it in the {blockRunPaneName} pane while the Run pane
                switches to the new full run.
              </DialogDescription>
            </DialogHeader>
            <DialogFooter>
              <DialogClose asChild>
                <Button variant="secondary">Not now</Button>
              </DialogClose>
              <DialogClose asChild>
                <Button onClick={requestFullRun}>Start full run</Button>
              </DialogClose>
            </DialogFooter>
          </DialogContent>
        </Dialog>
        {problemsDialog}
      </>
    );
  }
  if (stopOnly) {
    return null;
  }
  // The label alone doesn't say what a re-run carries; the tooltip does.
  return (
    <>
      <ControlTooltip
        content={
          runBlocked
            ? runBlockedReason
            : rerunEligible
              ? "Re-run with this run's inputs (opens the run form pre-filled)"
              : "Run workflow"
        }
        blocked={runBlocked}
      >
        <Button
          ref={runButton}
          size="default"
          className="h-8 border border-transparent px-3 disabled:pointer-events-none max-[719px]:px-2.5"
          disabled={runBlocked}
          onClick={requestFullRun}
        >
          <PlayIcon className="mr-2 size-4 max-[719px]:mr-0" />
          {/* Phones give the agent title this width; the label stays for screen readers. */}
          <span className="max-[719px]:sr-only">
            {rerunEligible ? "Re-run" : "Run"}
          </span>
        </Button>
      </ControlTooltip>
      {problemsDialog}
    </>
  );
}

type DocProblemsAsked = {
  problems: DocRunCheckProblem[];
  returnPoint: DocReturnPoint | null;
};

function DocProblemsRunDialog({
  asked,
  runButton,
  onClose,
  onRunAnyway,
}: {
  asked: DocProblemsAsked | null;
  runButton: RefObject<HTMLButtonElement | null>;
  onClose: () => void;
  onRunAnyway: () => void;
}) {
  // Fix problems hands focus to the Doc's problems list instead of the element Run was pressed from.
  const handedOff = useRef(false);
  // Closing clears `asked` before the close focus runs, and the closing frame still shows the last list.
  const last = useRef(asked);
  if (asked) last.current = asked;
  const shown = asked ?? last.current;
  const problems = shown?.problems ?? NO_DOC_PROBLEMS;
  const count = problems.length;
  return (
    <Dialog
      open={asked !== null}
      onOpenChange={(open) => {
        if (!open) onClose();
      }}
    >
      <DialogContent
        onCloseAutoFocus={(event) => {
          // The Doc can remount the line Run was pressed from while the question is open; Run takes over when
          // nothing in the Doc does (a top-level note), or the Run button that asked is gone.
          const target =
            resolveReturnPoint(document, last.current?.returnPoint ?? null) ??
            runButton.current;
          if (handedOff.current) event.preventDefault();
          else if (target) {
            event.preventDefault();
            target.focus({ preventScroll: true });
          }
          handedOff.current = false;
        }}
      >
        <DialogHeader>
          <DialogTitle>
            Run with {count} problem{count === 1 ? "" : "s"}?
          </DialogTitle>
          <DialogDescription>
            The run may fail, or do something you do not intend, at{" "}
            {count === 1 ? "this" : "these"}. Fix first, or run anyway.
          </DialogDescription>
        </DialogHeader>
        <ul
          data-doc-run-problems
          className="flex max-h-64 flex-col gap-2 overflow-y-auto text-sm"
        >
          {problems.map((problem) => (
            <li key={problem.key}>
              {problem.step && (
                <span className="block text-xs text-muted-foreground">
                  {problem.step}
                </span>
              )}
              <span className="block whitespace-pre-line [overflow-wrap:anywhere]">
                {problem.message}
              </span>
            </li>
          ))}
        </ul>
        <DialogFooter>
          <DialogClose asChild>
            <Button
              variant="secondary"
              onClick={() => {
                handedOff.current = true;
                window.dispatchEvent(
                  new CustomEvent<DocShowProblemsDetail>(
                    DOC_SHOW_PROBLEMS_EVENT,
                    {
                      detail: { returnPoint: asked?.returnPoint ?? null },
                    },
                  ),
                );
              }}
            >
              Fix problems
            </Button>
          </DialogClose>
          <DialogClose asChild>
            <Button onClick={onRunAnyway}>Run anyway</Button>
          </DialogClose>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

// About 13 letters.
const NAME_MIN_WIDTH = 120;

/**
 * With a run open the bar can run out of room. The run's id goes first, then the agent's name is cut, and once the
 * name has less than NAME_MIN_WIDTH the pane buttons give up their names. Each step is tried on the element and put
 * back within one task, so only the fitting one paints.
 */
function usePaneLabels() {
  const barRef = useRef<HTMLDivElement>(null);
  const nameRef = useRef<HTMLAnchorElement>(null);
  const [paneLabels, setPaneLabels] = useState<PaneLabelStep>("all");
  const computer = useStudioBrowserStore((s) => s.showsComputer);
  const runId = useStudioRunId();
  useLayoutEffect(() => {
    const bar = barRef.current;
    if (!bar || typeof ResizeObserver === "undefined") return;
    const fit = () => {
      const name = nameRef.current;
      const runCopy = bar.querySelector("[data-run-copy]");
      // The name is a text field while it is being changed. And while the run's copy button is open, the pointer
      // is on these buttons, so they must not move.
      if (!name || runCopy?.getBoundingClientRect().width) return;
      const shown = bar.dataset.paneLabels;
      const leaves = (step: PaneLabelStep, width: number) => {
        bar.dataset.paneLabels = step;
        return name.clientWidth >= Math.min(width, name.scrollWidth);
      };
      const next =
        !runId || leaves("all", Infinity)
          ? "all"
          : leaves("no-run-id", NAME_MIN_WIDTH)
            ? "no-run-id"
            : "none";
      bar.dataset.paneLabels = shown;
      setPaneLabels(next);
    };
    fit();
    const observer = new ResizeObserver(fit);
    for (const child of bar.children) observer.observe(child);
    return () => observer.disconnect();
    // A hidden name that changes resizes nothing, so these two measure again.
  }, [computer, runId]);
  return { barRef, nameRef, paneLabels };
}

export function StudioTopBar() {
  const workflowPermanentId = useWorkflowPermanentId();
  const workflowTitle = useWorkflowTitleStore((state) => state.title);
  const isGlobalWorkflow = useIsGlobalWorkflow();
  const workflowDeletedAt = useStudioWorkflowDeletedAt();
  const { panes, setOpenPanes } = useStudioPanes();
  const { workflowFindingsMenuItem } = usePageSlots();
  const toggleHistoryPanel = useToggleHistoryPanel();
  const [issueLogOpen, setIssueLogOpen] = useState(false);
  const menuButtonRef = useRef<HTMLButtonElement>(null);
  const { barRef, nameRef, paneLabels } = usePaneLabels();
  const contentDirty = useWorkflowSnapshotStore((s) => s.contentDirty);
  const hasChanges = useWorkflowHasChangesStore((s) => s.hasChanges);
  // Watching a run and authoring one are different jobs sharing this bar. The
  // workflow-mutating controls only earn their place while an authoring pane is
  // open — otherwise the bar's "Inputs" (workflow parameters) sits next to the
  // Run pane's own "Inputs" (this run's values), same word, different thing.
  const authoring = isAuthoringLayout(panes);
  // Unsaved work always keeps Save reachable, whichever panes are open.
  const showSave = authoring || contentDirty || hasChanges;
  // With no open issue the "…" menu is the way to the Issue log, so where there is one, every layout has the menu.
  const showMenu = authoring || !!workflowFindingsMenuItem;
  // Version comparison renders in the editor canvas: collapse to an
  // editor-only layout on entry (an explicit override, like the full-run
  // reset). Exiting doesn't restore the previous set — reopen as needed.
  const openVersionHistory = () => {
    setOpenPanes(["editor"], { byUser: true });
    toggleHistoryPanel();
  };
  return (
    <div
      ref={barRef}
      data-pane-labels={paneLabels}
      className="group/bar flex h-14 shrink-0 items-center gap-3 border-b border-border bg-slate-elevation2 px-4 max-[719px]:gap-2 max-[719px]:px-3"
    >
      <TitleSection
        editable={!isGlobalWorkflow && !workflowDeletedAt}
        nameRef={nameRef}
      />
      <PaneHeaderDivider />
      <StudioPaneToggles labels={paneLabels} />
      <div className="min-w-3 flex-1" />
      {workflowDeletedAt ? (
        // Legacy run-header tag idiom; every workflow-mutating action (save,
        // schedule, inputs, run) is gone with the agent. Run history stays
        // reachable from the run control.
        <span
          title={basicTimeFormat(workflowDeletedAt)}
          className="shrink-0 text-xs text-muted-foreground"
        >
          Agent deleted on {basicLocalTimeFormat(workflowDeletedAt)}
        </span>
      ) : isGlobalWorkflow ? (
        <div className="flex items-center gap-2">
          <RunStopButton stopOnly />
          <EditTemplateButton />
          <MakeACopyButton />
        </div>
      ) : (
        <div data-tour="editor-actions" className="flex items-center gap-2">
          <div className="flex items-center gap-1 empty:hidden">
            {/* Mounted whichever panes are open: it also holds the panel that ?findings= links open. */}
            {workflowPermanentId ? (
              <WorkflowFindingsButton
                workflowPermanentId={workflowPermanentId}
                title={workflowTitle}
                surface="editor"
                open={issueLogOpen}
                onOpenChange={setIssueLogOpen}
                returnFocus={() => menuButtonRef.current?.focus()}
              />
            ) : null}
            {showSave ? <SaveButton /> : null}
            {authoring ? (
              <PanelToggle
                content="schedules"
                label="Schedule"
                icon={<CalendarIcon className="size-4" />}
              />
            ) : null}
            {showMenu ? (
              <EditorOverflowMenu
                triggerClassName="h-8 w-8 rounded-md border-0 bg-transparent text-muted-foreground hover:bg-accent hover:text-accent-foreground"
                triggerRef={menuButtonRef}
                onIssueLog={() => setIssueLogOpen(true)}
                onVersionHistory={openVersionHistory}
                embedded
                leadingItems={authoring ? <PhoneTopBarItems /> : undefined}
              />
            ) : null}
          </div>
          {showSave || showMenu ? (
            <div className="h-6 w-px bg-border" aria-hidden />
          ) : null}
          <div className="flex items-center gap-2">
            {authoring ? <InputsToggle /> : null}
            <RunStopButton />
          </div>
        </div>
      )}
    </div>
  );
}
