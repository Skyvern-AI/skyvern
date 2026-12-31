import { parseAccountRefusal } from "../../workflowRun/accountRefusal";
import {
  getRunAttempt,
  runIsLogicallyFinal,
  runIsRetryWaiting,
} from "@/routes/workflows/workflowRun/runRetryState";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Link,
  useLocation,
  useNavigate,
  useParams,
  useSearchParams,
} from "react-router-dom";
import { usePostHog } from "posthog-js/react";

import { Status, type DownloadedFileInfo } from "@/api/types";
import { useActiveOrgId } from "@/store/ActiveOrgContext";

import {
  SELECTED_BLOCK_SEARCH_PARAM,
  SYSTEM_BLOCK_FOCUS_PARAM,
} from "@/routes/workflows/editor/hooks/useSelectedBlockUrlSync";
import {
  type RunPaneView,
  useRunPaneViewStore,
} from "@/store/useRunPaneViewStore";
import { useRunViewStore } from "@/store/RunViewStore";
import { useStudioBrowserStore } from "@/store/useStudioBrowserStore";
import { useWorkflowBlockSearchStore } from "@/store/WorkflowBlockSearchStore";
import {
  selectEmberComparison,
  useWorkflowPanelStore,
} from "@/store/WorkflowPanelStore";
import {
  commitYamlDraft,
  useWorkflowYamlEditorStore,
} from "@/store/WorkflowYamlEditorStore";
import { useDocOnScreen } from "../../editor/doc/useDocOnScreen";
import { useLocateBlockStore } from "../../editor/runValidation/useLocateBlockStore";
import {
  type WorkflowRunMilestoneCardProps,
  usePageSlots,
} from "@/store/PageSlots";
import {
  HAR_ANTI_BOT_DIAGNOSTIC,
  lostMailbox,
} from "@/util/failureCategoryDisplay";
import { cn, isRecord } from "@/util/utils";
import {
  FirstRunRecoveryGuidance,
  shouldShowRecoveryGuidance,
} from "@/components/onboarding/FirstRunRecoveryGuidance";
import { useCanReconnectMailbox } from "@/hooks/useCanReconnectMailbox";
import { useFeatureFlag } from "@/hooks/useFeatureFlag";
import { useOnboardingStateOptional } from "@/store/onboarding/useOnboardingState";
import {
  getRecoveryGuidanceRetryNavigation,
  RecoveryGuidanceTelemetry,
  retryRunHasStarted,
  type RecoveryGuidanceTelemetryContext,
} from "@/util/onboarding/recoveryGuidanceTelemetry";

import { useRefreshOnboardingOnRunCompletion } from "../../hooks/useRefreshOnboardingOnRunCompletion";
import { useWorkflowRunTimelineQuery } from "../../hooks/useWorkflowRunTimelineQuery";
import { useWorkflowRunWithWorkflowQuery } from "../../hooks/useWorkflowRunWithWorkflowQuery";
import { RunEvidenceDownload } from "../../workflowRun/RunEvidenceDownload";
import { WorkflowRunHumanInteraction } from "../../workflowRun/WorkflowRunHumanInteraction";
import { WorkflowRunTimeline } from "../../workflowRun/WorkflowRunTimeline";
import { WorkflowRunVerificationCodeForm } from "../../workflowRun/WorkflowRunVerificationCodeForm";
import { findRunCodeBlockFailure } from "../../workflowRun/codeBlockFailure";
import {
  pickDownloadedFileFilename,
  runDownloadRefresh,
} from "../../workflowRun/blockDownloadedFiles";
import {
  filterTimelineToAttempt,
  findActiveItem,
  findAwaitingHumanInteractionBlock,
  parseActiveIterationParam,
} from "../../workflowRun/workflowTimelineUtils";
import { isLoginInput } from "../../templateGuidance";
import { getOrderedRunParameters, getRerunNavigationState } from "../../utils";
import {
  buildFilmstrip,
  ELAPSED_NEVER_STARTED,
  formatElapsed,
  outputFieldEntries,
  resolveLandingSelectionId,
  runErrorCodes,
  runHasOutputs,
  runOutcomeFromStatus,
} from "../runProjections";
import {
  searchWithRunReference,
  SYSTEM_RUN_FOCUS_PARAM,
  toReadableSearch,
} from "../panes";
import {
  useStudioShellContext,
  useStudioWorkflowDeletedAt,
} from "../StudioShellContext";
import { useBrowserPaneView } from "../useBrowserPaneView";
import { useScrollEdges } from "../useScrollEdges";
import { useStudioPanes } from "../useStudioPanes";
import { formatFailureReason } from "../../workflowRun/failureReasonFormat";
import { codeFailureAdvice, matchFailureTips } from "./failureTips";
import { RunApiWebhooksView } from "./RunApiWebhooksView";
import { RunInputsSection, type RunInputMeta } from "./RunInputsSection";
import {
  useRunStatusNotifications,
  type WatchedRunStatuses,
} from "../../workflowRun/useRunStatusNotifications";
import { visitWorkflowBlocks } from "../../workflowBlockUtils";
import { type WorkflowBlockType } from "../../types/workflowTypes";
import {
  RunOutputsSection,
  type RunOutputError,
  type RunOutputFile,
} from "./RunOutputsSection";
import { failedBlockRuns, failingBlock } from "./failingBlock";
import { RunBlockCard } from "./RunBlockCard";
import { resolveCardSelection } from "./cardSelection";
import { pruneOutputsBag } from "./pruneBlockOutput";
import { RunValueSourcesContext, type PillTarget } from "./variableRunValue";
import { RunPlaceholder } from "./RunPlaceholder";
import { RunResults } from "./RunResults";
import { RunFeedback } from "@/components/feedback/RunFeedback";
import { readRunAnswer } from "./runAnswer";
import { RunAnswerView } from "./RunAnswerView";
import { RunHeaderFiles } from "./RunHeaderFiles";
import { RunSummaryStrip } from "./RunSummaryStrip";
import { type WorkflowRunBlock } from "../../types/workflowRunTypes";
import {
  ContinuedFailuresLine,
  FailureRecoveryActions,
  RunFailureLine,
} from "./RunFailurePresentation";
import { resolveEditorSelectionPin } from "./editorSelectionPin";
import { frameOf } from "./blockViews";
import { valuesStayClosed } from "./markedInputs";
import { definitionOf, useBlockView } from "./useBlockView";
import { resolveTimelineBlockJumpNodeId } from "./timelineBlockJump";

const RECOVERY_GUIDANCE_TREATMENT_SURFACE_FLAG =
  "RECOVERY_GUIDANCE_TREATMENT_SURFACE";

function isRunPaneView(value: string | null): value is RunPaneView {
  return (
    value === "timeline" ||
    value === "inputs" ||
    value === "outputs" ||
    value === "api" ||
    value === "results"
  );
}

type RunViewProps = {
  workflowRunId?: string;
  // The caller is still resolving which run to show; keep the placeholder in its
  // loading state rather than flashing the "no run yet" empty state.
  runIdPending?: boolean;
  onFix?: (failingLabel?: string | null) => void;
  onRetry?: () => void;
  milestoneRerun?: WorkflowRunMilestoneCardProps["rerun"];
  // False keeps the pinned step out of ?active= (a ?active= URL reloads into the run layout).
  mirrorSelectionToUrl?: boolean;
};

function isRunOutputError(value: unknown): value is RunOutputError {
  return isRecord(value);
}

function normalizeRunOutputErrors(value: unknown): RunOutputError[] {
  if (Array.isArray(value)) {
    return value.filter(isRunOutputError);
  }
  return [];
}

// The URL already says what to show. Every automatic landing decision defers to
// it, so the pane and the URL cannot end up naming different things. A pin in
// the store is not part of this: the auto-pin effect below writes one itself, so
// only that effect checks for a pre-existing pin it must not stomp.
function hasExplicitSelection(params: URLSearchParams): boolean {
  return (
    params.has(SYSTEM_RUN_FOCUS_PARAM) ||
    Boolean(params.get("active")) ||
    params.has("bl")
  );
}

// The step that the address names for a picked one. An action without an id of its own has no place in it.
function activeInUrl(pinnedFrameId: string | null): string | null {
  return pinnedFrameId && !/:\d+$/.test(pinnedFrameId) ? pinnedFrameId : null;
}

// Elapsed is derived from Date.now() during render, and nothing re-renders this
// pane on a schedule — so a live run's clock only advanced when a poll happened
// to return changed data, and visibly froze whenever it did not.
function useLiveClock(active: boolean) {
  const [, setTick] = useState(0);
  useEffect(() => {
    if (!active) {
      return;
    }
    const id = window.setInterval(() => setTick((tick) => tick + 1), 1000);
    return () => window.clearInterval(id);
  }, [active]);
}

/**
 * Overview pane body: the run timeline + step detail (under the summary strip),
 * with Inputs / Outputs / Code as sibling views. The view toggles live in the
 * pane header (RunPaneViewToggles) and share useRunPaneViewStore. Visuals
 * (live stream, screenshots, recordings) live in the Browser pane, which
 * follows this pane's selection via RunViewStore and ?active=.
 */
export function RunView({
  workflowRunId,
  runIdPending = false,
  onFix,
  onRetry,
  milestoneRerun,
  mirrorSelectionToUrl = true,
}: RunViewProps) {
  const { workflowRunMilestoneCard: WorkflowRunMilestoneCard } = usePageSlots();
  const { runId: pathRunId } = useParams();
  const queryOptions = { workflowRunId };
  // isLoading here, not isPending like RunTab: this query is enabled only once a run
  // id exists, so a disabled query means "no run" → fall through to the empty CTA.
  const {
    data: workflowRun,
    isLoading,
    isPlaceholderData: runIsPlaceholder,
    isError: statusUnavailable,
    isFetchedAfterMount: runStatusFetched,
    refetch: refetchRun,
  } = useWorkflowRunWithWorkflowQuery(queryOptions);
  useRefreshOnboardingOnRunCompletion(
    runIsPlaceholder ? undefined : workflowRun,
  );
  const {
    data: retainedTimeline,
    isPlaceholderData: timelineIsPlaceholder,
    isPending: timelineIsPending,
  } = useWorkflowRunTimelineQuery(queryOptions);
  // The timeline payload carries no run id of its own, so keepPreviousData serves
  // the previous run's timeline on both a switch and a clear.
  const timeline =
    !workflowRunId || timelineIsPlaceholder ? undefined : retainedTimeline;
  const currentTimeline = useMemo(
    () =>
      timeline
        ? filterTimelineToAttempt(
            timeline,
            workflowRun?.attempts ?? [],
            getRunAttempt(workflowRun ?? {}),
          )
        : undefined,
    [timeline, workflowRun],
  );
  const pinnedFrameId = useRunViewStore((s) => s.pinnedFrameId);
  const cardTimeline =
    (pinnedFrameId && pinnedFrameId !== "stream"
      ? timeline
      : currentTimeline) ?? [];
  const pinnedAutomatically = useRunViewStore((s) => s.pinnedAutomatically);
  const activeIteration = useRunViewStore((s) => s.activeIteration);
  const openedFiles = useRunViewStore((s) => s.openedFiles);
  const pinFrame = useRunViewStore((s) => s.pinFrame);
  const autoPinFrame = useRunViewStore((s) => s.autoPinFrame);
  const jumpToLive = useRunViewStore((s) => s.jumpToLive);
  const resetRunView = useRunViewStore((s) => s.reset);
  const deletedAt = useStudioWorkflowDeletedAt();
  const { panes: studioPanes, openPane, preserveNextEntry } = useStudioPanes();
  const runPaneOpen = studioPanes.includes("overview");
  const docOnScreen = useDocOnScreen();
  const reviewsEmber = useWorkflowPanelStore(selectEmberComparison);
  const postHog = usePostHog();
  const navigate = useNavigate();
  const location = useLocation();
  const [searchParams] = useSearchParams();
  const embedded = searchParams.get("embed") === "true";
  const requestedView = searchParams.get("view");
  const requestedActive = searchParams.get("active");
  const requestedIteration = requestedActive
    ? parseActiveIterationParam(searchParams.get("iteration"))
    : null;
  const searchParamsRef = useRef(searchParams);
  searchParamsRef.current = searchParams;
  const view = useRunPaneViewStore((s) => s.view);
  const setPaneView = useRunPaneViewStore((s) => s.setView);
  const resetPaneView = useRunPaneViewStore((s) => s.reset);
  // The run whose ?view= has reached the store; until then the store can name another tab.
  const [viewTakenFor, setViewTakenFor] = useState<string>();
  const selectionIsAutomatic =
    pinnedFrameId === null || pinnedFrameId === "stream" || pinnedAutomatically;
  const [watchedStatuses, setWatchedStatuses] = useState<WatchedRunStatuses>(
    () => new Set(),
  );
  const [focusedFileUrl, setFocusedFileUrl] = useState<string | null>(null);
  const [focusedValue, setFocusedValue] = useState<PillTarget | null>(null);
  const [closedBlockId, setClosedBlockId] = useState<string | null>(null);
  const activeOrgId = useActiveOrgId();
  const [retryDownload, setRetryDownload] = useState<{
    scope: string;
    file: RunOutputFile;
  } | null>(null);
  const finalized =
    !statusUnavailable && workflowRun
      ? runIsLogicallyFinal(workflowRun)
      : false;
  const userPinned = pinnedFrameId !== null && pinnedFrameId !== "stream";
  // Cached data can still say "running" for a run that has since ended, so a
  // follow starts only from a status fetched while this run is in view.
  const followingLive =
    Boolean(workflowRun) &&
    runStatusFetched &&
    !runIsPlaceholder &&
    !statusUnavailable &&
    !finalized &&
    !userPinned;
  // The run this view followed live, kept after it ends so the rows it opened
  // close. A pin ends it; a status outage does not.
  const [followedRunId, setFollowedRunId] = useState<string | undefined>();
  if (followingLive && followedRunId !== workflowRunId) {
    setFollowedRunId(workflowRunId);
  } else if (
    followedRunId !== undefined &&
    (followedRunId !== workflowRunId ||
      (userPinned &&
        !pinnedAutomatically &&
        workflowRun !== undefined &&
        !runIsPlaceholder &&
        !runIsLogicallyFinal(workflowRun)))
  ) {
    setFollowedRunId(undefined);
  }
  // A run seen running in this view, followed or not; only a failed run opened
  // already finished keeps the stopped-block reveal.
  const [watchedRunId, setWatchedRunId] = useState<string | undefined>();
  if (
    workflowRun !== undefined &&
    runStatusFetched &&
    !runIsPlaceholder &&
    !statusUnavailable &&
    !runIsLogicallyFinal(workflowRun) &&
    watchedRunId !== workflowRunId
  ) {
    setWatchedRunId(workflowRunId);
  }
  const followRunningBlock =
    followedRunId !== undefined && followedRunId === workflowRunId;
  const workflow = workflowRun?.workflow;
  const workflowPermanentId = workflow?.workflow_permanent_id;
  const onboarding = useOnboardingStateOptional();
  const recoveryGuidanceTreatmentSurfaceEnabled =
    useFeatureFlag(RECOVERY_GUIDANCE_TREATMENT_SURFACE_FLAG) === true;
  const recoveryGuidanceAssignment =
    onboarding?.recoveryGuidanceAssignment ?? null;
  const recoveryGuidanceTelemetryContext =
    useMemo<RecoveryGuidanceTelemetryContext | null>(() => {
      if (!recoveryGuidanceAssignment || !workflowRun) {
        return null;
      }
      return {
        organizationId: recoveryGuidanceAssignment.organization_id,
        experimentVersion: recoveryGuidanceAssignment.experiment_version,
        arm: recoveryGuidanceAssignment.arm,
        eligibleRunId: recoveryGuidanceAssignment.eligible_run_id,
        failureCategory:
          workflowRun.failure_category?.[0]?.reason_code ===
          HAR_ANTI_BOT_DIAGNOSTIC
            ? null
            : (workflowRun.failure_category?.[0]?.category ?? null),
      };
    }, [recoveryGuidanceAssignment, workflowRun]);
  const showFirstFailedRunRecovery = shouldShowRecoveryGuidance({
    assignment: recoveryGuidanceAssignment,
    workflowRunId: workflowRun?.workflow_run_id,
    treatmentSurfaceEnabled: recoveryGuidanceTreatmentSurfaceEnabled,
  });
  const recoveryGuidanceRetry = getRecoveryGuidanceRetryNavigation(
    location.state,
  );
  const reportedRecoveryRetryStartRef = useRef<string | null>(null);

  useEffect(() => {
    if (
      !recoveryGuidanceRetry ||
      !retryRunHasStarted({
        retryRunId: recoveryGuidanceRetry.retryRunId,
        observedRunId: workflowRun?.workflow_run_id,
        status: workflowRun?.status,
        startedAt: workflowRun?.started_at,
      }) ||
      reportedRecoveryRetryStartRef.current === recoveryGuidanceRetry.retryRunId
    ) {
      return;
    }
    reportedRecoveryRetryStartRef.current = recoveryGuidanceRetry.retryRunId;
    RecoveryGuidanceTelemetry.retryStarted(
      recoveryGuidanceRetry,
      recoveryGuidanceRetry.retryRunId,
    );
  }, [
    recoveryGuidanceRetry,
    workflowRun?.started_at,
    workflowRun?.status,
    workflowRun?.workflow_run_id,
  ]);

  const handleFirstFailedRunRetry = useCallback(() => {
    if (
      !workflowRun ||
      !workflowPermanentId ||
      !recoveryGuidanceTelemetryContext
    ) {
      return;
    }
    navigate(`/agents/${workflowPermanentId}/run`, {
      state: {
        ...getRerunNavigationState(workflowRun),
        recoveryGuidanceRetry: recoveryGuidanceTelemetryContext,
      },
    });
  }, [
    navigate,
    recoveryGuidanceTelemetryContext,
    workflowPermanentId,
    workflowRun,
  ]);

  // Last editor selection the canvas→run sync below acted on.
  const syncedBlockLabelRef = useRef<string | null>(null);

  // A pinned frame belongs to one run; drop it when the run changes.
  useEffect(() => {
    resetRunView();
    setWatchedStatuses(new Set());
    resetPaneView();
    // Adopt the standing editor selection without acting on it, so a cold open
    // and a run switch land via ?active= / the auto-pin one-shot rather than
    // racing them; the sync applies from the next selection change onward.
    syncedBlockLabelRef.current = searchParamsRef.current.get(
      SELECTED_BLOCK_SEARCH_PARAM,
    );
  }, [workflowRunId, resetRunView, resetPaneView]);

  // Rehydrate deep-linked selections on cold load, run switches, and browser
  // history changes that update ?active= / ?iteration= for the same run.
  const lastHydratedSelectionRef = useRef<{
    runId: string | undefined;
    active: string | null;
    iteration: number | null;
  } | null>(null);
  useEffect(() => {
    const previous = lastHydratedSelectionRef.current;
    if (
      previous !== null &&
      previous.runId === workflowRunId &&
      previous.active === requestedActive &&
      previous.iteration === requestedIteration
    ) {
      return;
    }
    lastHydratedSelectionRef.current = {
      runId: workflowRunId,
      active: requestedActive,
      iteration: requestedIteration,
    };

    const current = useRunViewStore.getState();
    if (requestedActive) {
      if (
        previous?.runId !== workflowRunId ||
        current.pinnedFrameId !== requestedActive ||
        current.activeIteration !== requestedIteration
      ) {
        pinFrame(requestedActive, requestedIteration);
      }
    } else if (
      previous !== null &&
      previous.runId === workflowRunId &&
      previous.active !== null &&
      (current.pinnedFrameId !== null || current.activeIteration !== null)
    ) {
      jumpToLive();
    }
  }, [
    jumpToLive,
    pinFrame,
    requestedActive,
    requestedIteration,
    workflowRunId,
  ]);

  useEffect(() => {
    if (isRunPaneView(requestedView)) {
      setPaneView(requestedView);
    } else if (requestedView !== "recording") {
      resetPaneView();
    }
    setViewTakenFor(workflowRunId);
  }, [requestedView, resetPaneView, setPaneView, workflowRunId]);

  // Mirror the pinned item to ?active= so selection survives reload. Skip the first
  // pass after a run change so the seed above doesn't fight the URL.
  const lastMirroredRunRef = useRef<string | undefined>(undefined);
  useEffect(() => {
    if (lastMirroredRunRef.current !== workflowRunId) {
      lastMirroredRunRef.current = workflowRunId;
      return;
    }
    // Build on the LIVE URL (the ref can be one render stale): a concurrent
    // navigation (block-run launch, pane toggle) is already visible there.
    const next = new URLSearchParams(
      window.location.search || searchParamsRef.current.toString(),
    );
    // Not mirroring also clears a selection left in the URL from before.
    const desired = mirrorSelectionToUrl ? activeInUrl(pinnedFrameId) : null;
    const desiredIteration =
      desired && activeIteration !== null ? String(activeIteration) : null;
    if (
      (next.get("active") ?? null) === desired &&
      (next.get("iteration") ?? null) === desiredIteration
    ) {
      return;
    }
    if (desired) {
      if (
        next.get("view") === "recording" &&
        !useRunViewStore.getState().pinnedAutomatically
      ) {
        next.delete("view");
      }
      next.set("active", desired);
    } else {
      next.delete("active");
    }
    if (desiredIteration) {
      next.set("iteration", desiredIteration);
    } else {
      next.delete("iteration");
    }
    const search = toReadableSearch(next);
    preserveNextEntry(search);
    navigate({ search }, { replace: true });
  }, [
    activeIteration,
    pinnedFrameId,
    workflowRunId,
    navigate,
    preserveNextEntry,
    mirrorSelectionToUrl,
  ]);

  // Stabilize an ?active=-only deep link by ADDING ?wr= when it's absent. Gated on
  // the Overview pane being open: RunView stays mounted while its pane is closed.
  //
  // The guard reads the LIVE URL, not this render's searchParams: a block-run launch
  // navigates to ?wr=&bl= via a separate router update, and this effect can fire from
  // a render whose searchParams closure predates it. Reading the live URL avoids
  // writing the stale latest-run id back over the new run (which reverted ?wr= and
  // dropped ?bl=, disabling the debug stream).
  useEffect(() => {
    if (!runPaneOpen) {
      return;
    }
    if (!workflowRunId) {
      return;
    }
    // Under the short /runs/{wr} URL the run is already named by the path, so
    // pinning ?wr= would only duplicate it; the pane reads the run from either.
    if (pathRunId === workflowRunId) {
      return;
    }
    if (new URLSearchParams(window.location.search).get("wr")) {
      return;
    }
    const live =
      window.location.search || searchParamsRef.current.toString() || "";
    if (new URLSearchParams(live).get("wr")) {
      return;
    }
    const search = searchWithRunReference(live, workflowRunId);
    preserveNextEntry(search);
    navigate({ search }, { replace: true });
  }, [runPaneOpen, workflowRunId, pathRunId, navigate, preserveNextEntry]);

  const frames = useMemo(
    () => buildFilmstrip(currentTimeline),
    [currentTimeline],
  );

  const outcome = runOutcomeFromStatus(workflowRun);
  // A user-canceled run isn't a failure — don't show the "run failed" CTA.
  const canceled = workflowRun?.status === Status.Canceled;
  // While a run switch is still serving the previous payload, this status belongs to the old run
  // but the id in scope is the new one — acting on the pair posts a run that has not failed.
  const failed =
    !statusUnavailable &&
    !runIsPlaceholder &&
    outcome === "failed" &&
    !canceled;
  useLiveClock(Boolean(workflowRun) && !finalized && !statusUnavailable);
  const finallyBlockLabel =
    workflowRun?.workflow?.workflow_definition?.finally_block_label ?? null;
  const landingSelectionId = useMemo(
    () =>
      resolveLandingSelectionId(frames, currentTimeline, finalized, (block) =>
        Boolean(frameOf(block)),
      ),
    [frames, currentTimeline, finalized],
  );
  const lostProvider = lostMailbox(workflowRun?.failure_category);
  const canReconnect = useCanReconnectMailbox(
    failed && !embedded ? lostProvider : null,
  );
  const codeFailure = useMemo(
    () =>
      lostProvider
        ? null
        : findRunCodeBlockFailure(
            workflowRun?.failure_reason,
            currentTimeline,
            finallyBlockLabel,
          ),
    [
      lostProvider,
      workflowRun?.failure_reason,
      currentTimeline,
      finallyBlockLabel,
    ],
  );
  const failedBlock = useMemo(
    () => failingBlock(currentTimeline, finallyBlockLabel),
    [currentTimeline, finallyBlockLabel],
  );
  const continuedFailures = useMemo(
    () =>
      outcome === "success" && !runIsPlaceholder
        ? failedBlockRuns(currentTimeline)
        : [],
    [outcome, runIsPlaceholder, currentTimeline],
  );
  const failureBlockId =
    codeFailure?.workflowRunBlockId ??
    failedBlock?.workflow_run_block_id ??
    null;

  // Landing the selection on the LAST timeline item — so the Browser pane
  // shows the final screenshot instead of an idle replay — happens on two
  // paths sharing this one-shot: cold-opening a deep link to an already-
  // finished run (?wr= with no ?active=), and a run watched live to its
  // running→terminal transition. Explicit choices always win (?active=, a
  // user's timeline pin, or — for the live-watch path — a pinned view pill),
  // and ?bl= block-iterate links keep their live debug surface.
  const autoPinDecidedForRunRef = useRef<string | undefined>(undefined);
  const watchedLiveRunRef = useRef<string | undefined>(undefined);
  useEffect(() => {
    if (!workflowRunId || autoPinDecidedForRunRef.current === workflowRunId) {
      return;
    }
    if (!workflowRun || !timeline) {
      return;
    }
    // On a run switch, keepPreviousData briefly serves the PREVIOUS run's
    // (finalized) run + timeline. Deciding auto-pin on it would lock THIS run's
    // one-shot to the old run's last frame and never re-decide; wait for the
    // new run's real payload.
    if (runIsPlaceholder || timelineIsPlaceholder) {
      return;
    }
    if (!runIsLogicallyFinal(workflowRun)) {
      // Still running: leave the one-shot open so the terminal transition of
      // a watched run lands the same last-item pin as a cold open.
      watchedLiveRunRef.current = workflowRunId;
      return;
    }
    autoPinDecidedForRunRef.current = workflowRunId;
    const watchedLive = watchedLiveRunRef.current === workflowRunId;
    const params = new URLSearchParams(
      window.location.search || searchParamsRef.current.toString(),
    );
    if (hasExplicitSelection(params)) {
      return;
    }
    // The short /runs/{wr} URL names the run in the path rather than ?wr=, so a
    // matching path id is the focused deep link too (parity with ?wr= cold open).
    const isFocusedDeepLink =
      params.get("wr") === workflowRunId || pathRunId === workflowRunId;
    // The normal Studio route resolves the latest run without naming it in the
    // URL. For failures, give its strip the same zero-click failed-block target.
    const isLatestRunRoute = !params.get("wr") && !pathRunId;
    if (!isFocusedDeepLink && !(failed && isLatestRunRoute)) {
      return;
    }
    if (useRunViewStore.getState().pinnedFrameId) {
      return;
    }
    // A view pill pinned mid-watch is an explicit choice; the ?active= write
    // that follows a pin would hand the pane back to the machine and override
    // it. (Cold opens skip this guard: a run swap resets the pill to auto in
    // useBrowserPaneView, possibly in this same effect flush.)
    if (watchedLive && useStudioBrowserStore.getState().view !== "auto") {
      return;
    }
    // A failed run lands on the block that killed it, so its Failure section
    // is on screen with zero clicks; anything else lands on the run's final
    // state so the Browser pane shows the final screenshot.
    const target =
      failed && failureBlockId ? failureBlockId : landingSelectionId;
    if (target) {
      autoPinFrame(target);
    }
  }, [
    workflowRunId,
    workflowRun,
    timeline,
    landingSelectionId,
    failed,
    failureBlockId,
    autoPinFrame,
    pathRunId,
    runIsPlaceholder,
    timelineIsPlaceholder,
  ]);

  // The run has opened: its first step is picked, and the address names it. The Browser pane reads it there.
  const [openedRunId, setOpenedRunId] = useState<string>();
  useEffect(() => {
    // Read live: the effect above may just have picked it.
    const { pinnedAutomatically: byItself, pinnedFrameId: picked } =
      useRunViewStore.getState();
    const onItsWay =
      mirrorSelectionToUrl &&
      byItself &&
      activeInUrl(picked) !== null &&
      requestedActive !== picked;
    if (autoPinDecidedForRunRef.current === workflowRunId && !onItsWay) {
      setOpenedRunId(workflowRunId);
    }
  }, [
    workflowRunId,
    workflowRun,
    timeline,
    runIsPlaceholder,
    timelineIsPlaceholder,
    pinnedFrameId,
    pinnedAutomatically,
    requestedActive,
    mirrorSelectionToUrl,
  ]);

  // This pane never hosts the live stream, so a "stream" pin (or no pin) follows
  // the live edge — the same resolution the Browser pane applies in useRunVisuals.
  const selectedId =
    pinnedFrameId && pinnedFrameId !== "stream"
      ? pinnedFrameId
      : landingSelectionId;
  const activeItem = useMemo(
    () =>
      findActiveItem(
        (selectedId ? timeline : currentTimeline) ?? [],
        selectedId,
        finalized,
        finallyBlockLabel,
      ),
    [timeline, currentTimeline, selectedId, finalized, finallyBlockLabel],
  );
  const cardBlock =
    resolveCardSelection(activeItem, cardTimeline)?.block ?? null;
  const cardBlockId = cardBlock?.workflow_run_block_id ?? null;
  const cardView = useBlockView(cardBlock, cardTimeline, workflowRun);
  const cardDefinition = definitionOf(cardBlock, workflowRun, cardTimeline);
  const {
    blockResult,
    setView: setBrowserView,
    visuals,
  } = useBrowserPaneView();
  const { isPaneOnScreen } = useStudioShellContext();
  const inPane =
    blockResult &&
    blockResult.block.workflow_run_block_id === cardBlockId &&
    isPaneOnScreen?.("browser")
      ? blockResult.frame?.draw === "file" || blockResult.pages === "none"
        ? "result"
        : "pages"
      : null;
  const pagesOutOfSight =
    inPane === null &&
    (visuals.blockResult?.pages === "drawn" ||
      visuals.blockResult?.pages === "closed") &&
    visuals.blockResult.block.workflow_run_block_id === cardBlockId;
  const showPages = () => {
    openPane("browser");
    setBrowserView(
      visuals.blockResult?.frame?.draw === "file" ? "result" : "screenshots",
    );
  };
  const { ref: scrollRef, edges } = useScrollEdges(view);
  if (
    closedBlockId !== null &&
    cardBlockId !== null &&
    cardBlockId !== closedBlockId
  ) {
    setClosedBlockId(null);
  }

  // Selecting a block on the editor canvas moves the run selection onto it, so
  // this pane's detail and the Browser pane's screenshot (which follows the
  // ?active= this pin mirrors to) both land on that block — the reverse of the
  // timeline→canvas jump in onBlockItemSelected. Gated on the label CHANGING:
  // re-resolving on every timeline poll would drag the pin off an action the
  // user picked in a different block.
  const selectedBlockLabel = searchParams.get(SELECTED_BLOCK_SEARCH_PARAM);
  useEffect(() => {
    // Nothing to resolve against yet; leave the label unadopted so it applies
    // once the timeline arrives.
    if (!timeline) {
      return;
    }
    if (selectedBlockLabel === syncedBlockLabelRef.current) {
      return;
    }
    syncedBlockLabelRef.current = selectedBlockLabel;
    const selection = {
      editorOpen: studioPanes.includes("editor"),
      runPaneOpen,
      finalized,
      blockRun: searchParamsRef.current.has("bl"),
      timeline,
      selectedBlockLabel,
      systemFocusLabel: searchParamsRef.current.get(SYSTEM_BLOCK_FOCUS_PARAM),
      pinnedFrameId: useRunViewStore.getState().pinnedFrameId,
    };
    // An explicit historical ID wins over the current attempt's same-label block.
    if (resolveEditorSelectionPin(selection) === null) return;
    const blockId = resolveEditorSelectionPin({
      ...selection,
      timeline: currentTimeline,
    });
    if (blockId) {
      pinFrame(blockId);
    }
  }, [
    selectedBlockLabel,
    timeline,
    currentTimeline,
    studioPanes,
    runPaneOpen,
    finalized,
    pinFrame,
  ]);

  const extractedInformation = useMemo<Record<string, unknown> | null>(() => {
    const outputs = workflowRun?.outputs;
    return isRecord(outputs) && "extracted_information" in outputs
      ? (outputs.extracted_information as Record<string, unknown>)
      : null;
  }, [workflowRun]);

  const downloadScope =
    workflowRun && !runIsPlaceholder
      ? JSON.stringify([
          activeOrgId,
          workflowRun.workflow_run_id,
          getRunAttempt(workflowRun),
        ])
      : null;
  const downloadedFiles = useMemo<RunOutputFile[]>(() => {
    const filenameByUrl = new Map<string, string>();
    const files: RunOutputFile[] = [];
    const seen = new Set<string>();
    const pushFile = (url: string, file?: DownloadedFileInfo) => {
      if (seen.has(url)) {
        return;
      }
      seen.add(url);
      const output: RunOutputFile = {
        url,
        filename:
          file?.filename || pickDownloadedFileFilename(url, filenameByUrl),
        size: file?.file_size ?? null,
      };
      const refresh = runDownloadRefresh(url, file, refetchRun);
      if (refresh && downloadScope) {
        output.refreshHref = async () => {
          const selection = { scope: downloadScope, file: output };
          setRetryDownload(selection);
          const refreshed = await refresh();
          if (refreshed && refreshed !== url) {
            setRetryDownload((current) =>
              current === selection ? null : current,
            );
          }
          return refreshed;
        };
      }
      files.push(output);
    };
    for (const file of workflowRun?.downloaded_files ?? []) {
      if (file.filename) {
        filenameByUrl.set(file.url, file.filename);
      }
      pushFile(file.url, file);
    }
    // Prefer rich metadata first; URL fallback only fills gaps without duplicating.
    for (const url of workflowRun?.downloaded_file_urls ?? []) {
      pushFile(url);
    }
    if (
      retryDownload &&
      retryDownload.scope === downloadScope &&
      !seen.has(retryDownload.file.url)
    ) {
      files.push({ ...retryDownload.file, retryOnly: true });
    }
    return files;
  }, [workflowRun, refetchRun, downloadScope, retryDownload]);

  useEffect(() => {
    if (!focusedFileUrl) {
      return;
    }
    const timer = window.setTimeout(() => setFocusedFileUrl(null), 2000);
    return () => window.clearTimeout(timer);
  }, [focusedFileUrl]);
  useEffect(() => {
    if (!focusedValue) {
      return;
    }
    const timer = window.setTimeout(() => setFocusedValue(null), 2000);
    return () => window.clearTimeout(timer);
  }, [focusedValue]);
  const showPaneView = useCallback(
    (nextView: RunPaneView) => {
      setPaneView(nextView);
      const next = new URLSearchParams(location.search);
      next.set("view", nextView);
      navigate({ search: toReadableSearch(next) }, { replace: true });
    },
    [location.search, navigate, setPaneView],
  );
  const openOutputFile = useCallback(
    (url: string) => {
      setFocusedFileUrl(url);
      showPaneView("outputs");
    },
    [showPaneView],
  );
  const showVariableValue = useCallback(
    (target: PillTarget) => {
      if (target.view === "outputs" && target.blockId) {
        pinFrame(target.blockId);
      }
      setFocusedValue(target);
      showPaneView(target.view);
    },
    [pinFrame, showPaneView],
  );

  const runErrors = useMemo<RunOutputError[]>(() => {
    return normalizeRunOutputErrors(workflowRun?.errors);
  }, [workflowRun]);
  const failureErrorCodes = useMemo(
    () => runErrorCodes(runErrors),
    [runErrors],
  );

  const runInputs = useMemo(() => {
    const definitionParameters =
      workflowRun?.workflow?.workflow_definition?.parameters;
    const runParameters =
      (workflowRun?.parameters as Record<string, unknown> | undefined) ?? {};
    const parameters = getOrderedRunParameters(
      definitionParameters,
      runParameters,
    );
    const meta: RunInputMeta[] = [];
    const pushMeta = (
      label: string,
      value: unknown,
      href?: (value: string) => string,
    ) => {
      if (value === null || value === undefined || value === "") {
        return;
      }
      const text = typeof value === "string" ? value : JSON.stringify(value);
      meta.push({ label, value: text, to: href?.(text) });
    };
    const startedBy = workflowRun?.started_by;
    meta.push(
      { label: "Browser", value: workflowRun?.browser_type ?? "" },
      {
        label: "Started by",
        value: startedBy
          ? [startedBy.title, startedBy.detail].filter(Boolean).join(" · ")
          : "",
      },
      { label: "Webhook", value: workflowRun?.webhook_callback_url ?? "" },
    );
    // Task 2.0 runs store TOTP config on task_v2, not the top-level run.
    pushMeta(
      "TOTP URL",
      workflowRun?.totp_verification_url ??
        workflowRun?.task_v2?.totp_verification_url,
    );
    pushMeta(
      "TOTP identifier",
      workflowRun?.totp_identifier ?? workflowRun?.task_v2?.totp_identifier,
    );
    pushMeta("Proxy", workflowRun?.proxy_location);
    pushMeta("Extra HTTP headers", workflowRun?.extra_http_headers);
    pushMeta(
      "Browser session",
      workflowRun?.browser_session_id,
      (id) => `/browser-session/${id}/stream`,
    );
    pushMeta(
      "Browser profile",
      workflowRun?.browser_profile_id,
      (id) => `/browser-profiles/${id}`,
    );
    pushMeta("Max screenshot scrolls", workflowRun?.max_screenshot_scrolls);
    return { parameters, meta };
  }, [workflowRun]);

  const outputBlockTypes = useMemo(() => {
    const types = new Map<string, WorkflowBlockType>();
    visitWorkflowBlocks(
      workflowRun?.workflow?.workflow_definition?.blocks ?? [],
      (block) => {
        types.set(block.label, block.block_type);
      },
    );
    return types;
  }, [workflowRun]);

  const outputSections = useMemo(
    () =>
      new Set(
        pruneOutputsBag(
          Object.fromEntries(outputFieldEntries(workflowRun?.outputs)),
          outputBlockTypes,
        ).map((section) => section.title),
      ),
    [workflowRun?.outputs, outputBlockTypes],
  );

  // Task 2.0 runs carry their output (and any webhook failure) on task_v2,
  // not on the workflow-run outputs field.
  const observerOutput = workflowRun?.task_v2?.output ?? null;
  const answer = useMemo(() => {
    const { complete, ...found } = readRunAnswer(
      currentTimeline ?? [],
      workflowRun?.outputs,
    );
    return { ...found, complete: complete && !observerOutput };
  }, [currentTimeline, workflowRun?.outputs, observerOutput]);
  // The open Browser pane can show this very answer, large. Of a download it draws only the file, not the values,
  // and for a picked action it shows the page.
  const answerFitsPane = Boolean(
    isPaneOnScreen?.("browser") &&
    selectedId === answer.step &&
    cardView?.made.some(({ kind }) => kind !== "files"),
  );

  useRunStatusNotifications({
    run: workflowRun ?? { status: Status.Created },
    title: workflowRun?.workflow?.title,
    watched: watchedStatuses,
  });

  const webhookFailureReason =
    workflowRun?.task_v2?.webhook_failure_reason ??
    workflowRun?.webhook_failure_reason ??
    null;

  const hasOutputs = runHasOutputs(workflowRun) || downloadedFiles.length > 0;

  const awaitingHumanInteraction = currentTimeline
    ? findAwaitingHumanInteractionBlock(currentTimeline)
    : null;
  const runPrompts = workflowRun ? (
    <>
      <WorkflowRunVerificationCodeForm
        workflowRunId={workflowRun.workflow_run_id}
      />
      {awaitingHumanInteraction ? (
        <WorkflowRunHumanInteraction
          workflowRunBlock={awaitingHumanInteraction}
        />
      ) : null}
    </>
  ) : null;
  const milestoneCard =
    WorkflowRunMilestoneCard &&
    workflowRun &&
    viewTakenFor === workflowRunId &&
    runPaneOpen &&
    !runIsPlaceholder &&
    runIsLogicallyFinal(workflowRun) &&
    workflowRun.status === Status.Completed ? (
      <WorkflowRunMilestoneCard
        workflowRunId={workflowRun.workflow_run_id}
        hasLoginInput={workflow?.workflow_definition?.parameters?.some(
          isLoginInput,
        )}
        rerun={embedded ? undefined : milestoneRerun}
        // It waits for the answer above it, which comes with the timeline.
        hidden={
          view !== "timeline" || timelineIsPending || timelineIsPlaceholder
        }
      />
    ) : null;

  if (view === "results") {
    return (
      <div className="flex h-full min-h-0 flex-col gap-2 p-2">
        {runPrompts}
        {milestoneCard}
        <div className="min-h-0 flex-1">
          <RunResults runInView={workflowRun} />
        </div>
      </div>
    );
  }

  if (!workflowRun) {
    return (
      <RunPlaceholder
        unavailable={statusUnavailable}
        loading={
          isLoading ||
          runIdPending ||
          (Boolean(workflowRunId) && runIsPlaceholder)
        }
      />
    );
  }

  // Same rule as the summary strip: created_at is always set, so falling back to
  // it shows a queued run an elapsed time it never accrued. The never-started
  // sentinel is dropped so the timeline omits the value entirely rather than
  // rendering a bare dash.
  const elapsedValue = formatElapsed(
    workflowRun.started_at ?? null,
    finalized ? (workflowRun.finished_at ?? null) : null,
  );
  // Once finalized the strip computes the duration from the run's own
  // endpoints; only a live run needs the ticking value.
  const liveElapsed =
    finalized || elapsedValue === ELAPSED_NEVER_STARTED ? null : elapsedValue;
  // When the editor is open and the label is unique on the canvas, focus that
  // block's node. Shared by the block row and its action rows.
  const focusCanvasBlock = (block: WorkflowRunBlock) => {
    const handle = useWorkflowBlockSearchStore.getState().handle;
    if (!handle) {
      return;
    }
    const nodeId = resolveTimelineBlockJumpNodeId({
      editorOpen: studioPanes.includes("editor"),
      targets: handle.getTargets(),
      label: block.label,
    });
    if (!nodeId) return;
    // The canvas stays mounted behind the Doc; the Doc scrolls to and flashes a located block instead.
    if (docOnScreen) useLocateBlockStore.getState().requestLocate(nodeId);
    else handle.focusBlock(nodeId);
  };
  const selectTimelineBlock = (block: WorkflowRunBlock) => {
    pinFrame(block.workflow_run_block_id);
    focusCanvasBlock(block);
    postHog.capture("run.block.opened", { block_type: block.block_type });
  };
  const refusal = parseAccountRefusal(workflowRun.failure_reason);
  const openAccountPicker = async (label: string) => {
    openPane("editor", { selectedBlockLabel: label });
    // A draft that does not commit keeps YAML open, with its error.
    if (
      useWorkflowYamlEditorStore.getState().active &&
      !(await commitYamlDraft(false))
    )
      return;
    const panel = useWorkflowPanelStore.getState();
    if (selectEmberComparison(panel)) return;
    // Two versions side by side leave no step to edit.
    if (panel.workflowPanelState.data?.showComparison)
      panel.setWorkflowPanelState({ active: false, content: "history" });
    // The opened pane, or the view that was under YAML, is on screen in the next frame.
    requestAnimationFrame(() => {
      const nodeId = resolveTimelineBlockJumpNodeId({
        editorOpen: true,
        targets:
          useWorkflowBlockSearchStore.getState().handle?.getTargets() ?? [],
        label,
      });
      if (nodeId)
        useLocateBlockStore
          .getState()
          .requestLocate(nodeId, { openSettings: true });
    });
  };
  const failedLabel = failedBlock?.label;
  // A review of Ember's changes shows no step to edit until the person has answered it.
  const chooseAccount =
    !embedded && !deletedAt && !reviewsEmber && failedLabel
      ? () => void openAccountPicker(failedLabel)
      : undefined;
  const failureReason = refusal
    ? { headline: refusal.title, detail: null }
    : formatFailureReason(workflowRun.failure_reason ?? "The run failed.");
  const failureHeadline = codeFailure
    ? cardBlockId === codeFailure.workflowRunBlockId && cardView?.failed
      ? cardView.sentence
      : codeFailure.title
    : failureReason.headline;
  const reasonInPane =
    inPane === "result" &&
    cardBlock?.failure_reason &&
    workflowRun.failure_reason?.includes(cardBlock.failure_reason);
  const failureDetail = failureReason.detail;
  const adviceInPane = inPane === "result" && cardBlockId === failureBlockId;
  const failureTips = [
    ...(codeFailure && !adviceInPane
      ? [codeFailureAdvice(codeFailure, workflowRun)]
      : []),
    ...matchFailureTips(workflowRun),
  ];
  // Editing code cannot reach a sandbox that was never available, or an inbox that
  // Skyvern can't read, so a fault the block did not cause offers no Ember session
  // that would rewrite working code.
  const showFix =
    !lostProvider && (codeFailure === null || codeFailure.recovery !== "retry");
  const hasFixAction = Boolean(!refusal && onFix && showFix);
  const recovery =
    failed && !embedded ? (
      <>
        <FailureRecoveryActions
          reconnectProvider={canReconnect ? lostProvider : null}
          secondaryRetry={!!refusal}
          onFix={
            onFix && hasFixAction
              ? () => onFix(failedBlock?.label ?? null)
              : undefined
          }
          onRetry={onRetry}
        />
        {onRetry &&
        showFirstFailedRunRecovery &&
        recoveryGuidanceTelemetryContext ? (
          <FirstRunRecoveryGuidance
            telemetryContext={recoveryGuidanceTelemetryContext}
            workflowPermanentId={workflowPermanentId}
            onRetry={handleFirstFailedRunRetry}
          />
        ) : null}
      </>
    ) : null;
  const feedback =
    !statusUnavailable &&
    !runIsPlaceholder &&
    !canceled &&
    runIsLogicallyFinal(workflowRun) ? (
      <RunFeedback
        targetType="workflow_run"
        targetId={workflowRun.workflow_run_id}
        prompt={null}
      />
    ) : null;

  return (
    <div
      ref={scrollRef}
      className={cn(
        "flex h-full min-h-0 min-w-0 flex-col gap-2 overflow-y-auto overflow-x-hidden p-2",
        edges.bottom &&
          "max-md:[mask-image:linear-gradient(to_bottom,#000_calc(100%-2.5rem),transparent)]",
      )}
    >
      {runPrompts}
      {embedded ||
      !(
        workflowRun.retried_from_workflow_run_id ||
        workflowRun.retried_by_workflow_run_id
      ) ? null : (
        <div className="flex shrink-0 flex-wrap items-center gap-x-3 gap-y-1">
          {workflowRun.retried_from_workflow_run_id ? (
            <Link
              className="text-xs text-muted-foreground underline-offset-2 hover:text-foreground hover:underline"
              to={`/runs/${workflowRun.retried_from_workflow_run_id}`}
            >
              Retried from {workflowRun.retried_from_workflow_run_id}
            </Link>
          ) : null}
          {workflowRun.retried_by_workflow_run_id ? (
            <Link
              className="text-xs text-muted-foreground underline-offset-2 hover:text-foreground hover:underline"
              to={`/runs/${workflowRun.retried_by_workflow_run_id}`}
            >
              Retried by {workflowRun.retried_by_workflow_run_id}
            </Link>
          ) : null}
        </div>
      )}
      {/* On Overview it stands below the answer. */}
      {view === "timeline" ? null : milestoneCard}

      {view === "timeline" ? (
        <div className="flex flex-1 flex-col gap-2">
          <div className="flex shrink-0 flex-col gap-3 rounded-lg bg-slate-elevation3 p-3">
            <RunSummaryStrip
              workflowRun={workflowRun}
              timeline={currentTimeline}
              liveElapsed={statusUnavailable ? null : liveElapsed}
              statusUnavailable={statusUnavailable}
              trailing={feedback}
            />
            {!embedded &&
            !statusUnavailable &&
            finalized &&
            workflowRun.status === Status.Completed ? (
              <div className="flex flex-col gap-1.5 empty:hidden">
                <RunHeaderFiles
                  files={downloadedFiles.filter((file) => !file.retryOnly)}
                  onOpenFile={openOutputFile}
                />
                {/* Whether the pane does show it is known once the run has opened. Else it comes with the steps. */}
                {!currentTimeline ||
                (answerFitsPane && openedRunId !== workflowRunId) ? null : (
                  <RunAnswerView
                    key={`${workflowRun.workflow_run_id} ${answer.step} ${isPaneOnScreen?.("browser")}`}
                    answer={answer}
                    inPane={answerFitsPane && inPane === "result"}
                    onSeeOutputs={() => showPaneView("outputs")}
                  />
                )}
              </div>
            ) : null}
            {!embedded &&
            !statusUnavailable &&
            !runIsPlaceholder &&
            finalized &&
            (workflowRun.ember_session_id ?? workflowRun.copilot_session_id) ? (
              <RunEvidenceDownload
                key={workflowRun.workflow_run_id}
                workflowRunId={workflowRun.workflow_run_id}
              />
            ) : null}
            {failed || runIsRetryWaiting(workflowRun) ? (
              <RunFailureLine
                refusal={refusal}
                onChooseAccount={chooseAccount}
                workflowRun={workflowRun}
                errorCodes={failureErrorCodes}
                headline={reasonInPane ? null : failureHeadline}
                detail={failureDetail}
                tips={failureTips}
              >
                {recovery}
              </RunFailureLine>
            ) : null}
          </div>
          {milestoneCard}
          {continuedFailures.length > 0 ? (
            <ContinuedFailuresLine
              count={continuedFailures.length}
              firstLabel={continuedFailures[0]!.label}
              onJump={() => selectTimelineBlock(continuedFailures[0]!)}
            />
          ) : null}
          {/* Never less than four rows: a pane that is too low for them scrolls. */}
          <div className="shrink-0 grow basis-32 overflow-hidden">
            <WorkflowRunTimeline
              workflowRunId={workflowRunId}
              hideBorder
              hideHeader
              revealActiveItem={!selectionIsAutomatic}
              stoppedBlockId={failureBlockId}
              followRunningBlock={followRunningBlock}
              revealStoppedBlock={watchedRunId !== workflowRunId}
              activeItem={activeItem}
              activeIteration={activeIteration}
              onActionItemSelected={(item) => {
                // Pin first: the canvas→run sync sees a pin already inside
                // this block and leaves it on the action instead of
                // bouncing back to the block header.
                pinFrame(item.action.action_id);
                focusCanvasBlock(item.block);
              }}
              onBlockItemSelected={selectTimelineBlock}
              onThoughtItemSelected={(thought) => {
                pinFrame(thought.thought_id);
              }}
              onLiveStreamSelected={() => {
                pinFrame("stream");
              }}
              onIterationSelected={(loopBlock, iterationIndex) => {
                pinFrame(loopBlock.workflow_run_block_id, iterationIndex);
              }}
            />
          </div>
          <RunValueSourcesContext.Provider
            value={{
              workflowRunId: workflowRun.workflow_run_id,
              workflowId: workflow?.workflow_id ?? null,
              workflowPermanentId: workflow?.workflow_permanent_id ?? null,
              workflowTitle: workflow?.title ?? null,
              browserSessionId: workflowRun.browser_session_id ?? null,
              definitionParameters:
                workflow?.workflow_definition?.parameters ?? [],
              definitionBlocks: workflow?.workflow_definition?.blocks ?? [],
              timeline: cardTimeline,
              activeItem,
              outputSections,
              runOutputs: workflowRun.outputs,
              hidesValuesOf: (workflowRunBlockId) =>
                valuesStayClosed(workflowRun, openedFiles, workflowRunBlockId),
              showValue: showVariableValue,
            }}
          >
            <RunBlockCard
              activeItem={activeItem}
              timeline={cardTimeline}
              runFinalized={finalized}
              definitionBlocks={
                cardDefinition
                  ? [cardDefinition]
                  : workflow?.workflow_definition?.blocks
              }
              runParameters={runInputs.parameters}
              view={cardView}
              inPane={inPane}
              errorShown={
                inPane === "result" ||
                (failed && cardBlockId === failureBlockId)
              }
              onShowPages={pagesOutOfSight ? showPages : undefined}
              closedBlockId={closedBlockId}
              onClosedBlockIdChange={setClosedBlockId}
            />
          </RunValueSourcesContext.Provider>
        </div>
      ) : view === "inputs" ? (
        <div className="-mx-2 min-h-0 flex-1 overflow-y-auto px-2">
          <RunInputsSection
            parameters={runInputs.parameters}
            meta={runInputs.meta}
            rawInputs={workflowRun.parameters ?? {}}
            focused={focusedValue?.view === "inputs" ? focusedValue : null}
          />
        </div>
      ) : view === "api" ? (
        <div className="min-h-0 flex-1 overflow-y-auto">
          <RunApiWebhooksView
            workflowRun={workflowRun}
            statusUnavailable={statusUnavailable}
            watchedStatuses={watchedStatuses}
            onWatchedStatusesChange={setWatchedStatuses}
          />
        </div>
      ) : (
        <div className="-mx-2 min-h-0 flex-1 overflow-y-auto px-2">
          {hasOutputs ? (
            <RunOutputsSection
              outputs={workflowRun.outputs}
              extractedInformation={extractedInformation}
              files={downloadedFiles}
              errors={runErrors}
              observerOutput={observerOutput}
              webhookFailureReason={webhookFailureReason}
              blockTypes={outputBlockTypes}
              focusedFileUrl={focusedFileUrl}
              focusedPath={
                focusedValue?.view === "outputs" ? focusedValue.path : null
              }
            />
          ) : (
            <div className="flex h-full items-center justify-center text-sm text-muted-foreground">
              {/* A run that hasn't finished has no outputs *yet*. Stating the
                  finished fact while it is still working reads as "this run
                  produced nothing". */}
              {finalized
                ? "No output captured for this run"
                : "Outputs appear when the run finishes"}
            </div>
          )}
        </div>
      )}
    </div>
  );
}
