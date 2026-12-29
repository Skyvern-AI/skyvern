import {
  getRunAttempt,
  runIsLogicallyActive,
  runIsLogicallyFinal,
  runIsExecuting,
} from "@/routes/workflows/workflowRun/runRetryState";
import { useMemo, useState } from "react";
import { useSearchParams } from "react-router-dom";

import {
  ActionTypes,
  Status,
  WorkflowRunStatusApiResponseWithWorkflow,
} from "@/api/types";

import { statusIsAFailureType } from "@/routes/tasks/types";
import {
  isAction,
  isObserverThought,
  isWorkflowRunBlock,
  WorkflowRunTimelineItem,
} from "@/routes/workflows/types/workflowRunTypes";
import { useRunViewStore } from "@/store/RunViewStore";

import { useWorkflowRunTimelineQuery } from "../hooks/useWorkflowRunTimelineQuery";
import { useWorkflowRunWithWorkflowQuery } from "../hooks/useWorkflowRunWithWorkflowQuery";
import { getRecordingUrls } from "../workflowRun/recordingUrls";
import {
  filterTimelineToAttempt,
  findActiveItem,
  findBlockSurroundingAction,
  findTimelineBlock,
  resolveScreenshotBlockId,
} from "../workflowRun/workflowTimelineUtils";
import type { BlockInPane } from "./runview/BlockResultViews";
import { paneOf } from "./runview/blockViews";
import { type HeroSelection } from "./runview/HeroScreenshot";
import { definitionOf, useBlockView } from "./runview/useBlockView";
import { useFilePages } from "./runview/useFilePages";
import { useHeroScreenshot } from "./runview/useHeroScreenshot";
import {
  buildFilmstrip,
  resolveLandingSelectionId,
  runOutcomeFromStatus,
} from "./runProjections";

export type RunVisuals = {
  workflowRun: WorkflowRunStatusApiResponseWithWorkflow | undefined;
  timeline: WorkflowRunTimelineItem[] | undefined;
  running: boolean;
  executing: boolean;
  failed: boolean;
  finalized: boolean;
  provisioning: boolean;
  isPaused: boolean;
  recordingUrls: string[];
  recordingArchived: boolean;
  hasScreenshots: boolean;
  // Not yet known: the timeline or the selected block/thought's artifacts are loading.
  screenshotsPending: boolean;
  // ?active= pins a specific step (anything but the live-edge "stream" pin).
  scrubbing: boolean;
  heroSelection: HeroSelection | null;
  // What the selected block read or made, where that stands in place of its screenshot.
  blockResult: BlockInPane | null;
};

function hasActionScreenshot(selection: HeroSelection | null): boolean {
  return (
    selection?.kind === "action" &&
    Boolean(
      selection.artifactId ||
      (selection.stepId && selection.actionOrder != null),
    )
  );
}

/**
 * The inspected run's visual state for the Browser pane, derived the same way
 * RunView drives its hero: ?active= (or the live edge) picks the timeline item,
 * and screenshots resolve per element kind (action → own artifact, container
 * block → leaf block, thought → LLM screenshot).
 */
export function useRunVisuals(
  workflowRunId: string | undefined,
  // Only a pane that inspects the run shows a block's result, so nothing is loaded for one elsewhere.
  withBlockResult = false,
): RunVisuals {
  const queryOptions = { workflowRunId };
  const { data: workflowRun } = useWorkflowRunWithWorkflowQuery(queryOptions);
  const {
    data: retainedTimeline,
    isPlaceholderData: timelineIsPlaceholder,
    isFetching: timelineFetching,
  } = useWorkflowRunTimelineQuery(queryOptions);
  // The timeline payload carries no run id of its own, so keepPreviousData serves
  // the previous run's timeline on both a switch and a clear. It also bridges this
  // run's own refetch on a status change (status is in the query key); those rows
  // stay, or replay pills blink off mid-run.
  const [loadedTimelineRunId, setLoadedTimelineRunId] = useState<string>();
  if (
    workflowRunId &&
    !timelineIsPlaceholder &&
    retainedTimeline !== undefined &&
    loadedTimelineRunId !== workflowRunId
  ) {
    setLoadedTimelineRunId(workflowRunId);
  }
  const timeline =
    !workflowRunId ||
    (timelineIsPlaceholder && loadedTimelineRunId !== workflowRunId)
      ? undefined
      : retainedTimeline;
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
  const [searchParams] = useSearchParams();
  const activeParam = searchParams.get("active");
  // The Overview pane's loop-iteration selection isn't in the URL; read it from the
  // shared store so a selected iteration's screenshot resolves here too.
  const activeIteration = useRunViewStore((s) => s.activeIteration);

  const outcome = runOutcomeFromStatus(workflowRun);
  const running = Boolean(workflowRun && runIsLogicallyActive(workflowRun));
  const executing = Boolean(workflowRun && runIsExecuting(workflowRun));
  // A user-canceled run isn't a failure — its replay defaults like a success.
  const canceled = workflowRun?.status === Status.Canceled;
  const failed = outcome === "failed" && !canceled;
  const finalized = workflowRun ? runIsLogicallyFinal(workflowRun) : false;
  const provisioning =
    workflowRun?.status === Status.Created ||
    workflowRun?.status === Status.Queued;
  const isPaused = workflowRun?.status === Status.Paused;

  const recordingUrls = useMemo(
    () => getRecordingUrls(workflowRun),
    [workflowRun],
  );

  const frames = useMemo(
    () => buildFilmstrip(currentTimeline),
    [currentTimeline],
  );
  const scrubbing = activeParam != null && activeParam !== "stream";
  const landingSelectionId = useMemo(
    () => resolveLandingSelectionId(frames, currentTimeline, finalized),
    [frames, currentTimeline, finalized],
  );
  const selectedFrameId = scrubbing ? activeParam : landingSelectionId;
  const finallyBlockLabel =
    workflowRun?.workflow?.workflow_definition?.finally_block_label ?? null;
  const activeItem = useMemo(
    () =>
      findActiveItem(
        (selectedFrameId ? timeline : currentTimeline) ?? [],
        selectedFrameId,
        finalized,
        finallyBlockLabel,
      ),
    [timeline, currentTimeline, selectedFrameId, finalized, finallyBlockLabel],
  );

  const heroSelection = useMemo<HeroSelection | null>(() => {
    if (isAction(activeItem)) {
      return {
        kind: "action",
        artifactId: activeItem.screenshot_artifact_id ?? null,
        stepId: activeItem.step_id ?? null,
        actionOrder: activeItem.action_order ?? null,
        // The full timeline, not the current attempt's: a pinned action may belong to an earlier attempt.
        workflowRunBlockId:
          activeItem.action_type === ActionTypes.NullAction
            ? (buildFilmstrip(timeline).find(
                (frame) => frame.id === activeItem.action_id,
              )?.blockId ?? null)
            : null,
      };
    }
    if (isWorkflowRunBlock(activeItem)) {
      const screenshotBlockId = resolveScreenshotBlockId(
        timeline ?? [],
        activeItem,
        activeIteration,
      );
      const block = findTimelineBlock(timeline ?? [], screenshotBlockId);
      const selection: HeroSelection = {
        kind: "block",
        workflowRunBlockId: screenshotBlockId,
        blockType: block?.block_type ?? activeItem.block_type ?? null,
      };
      if (block?.status && statusIsAFailureType({ status: block.status })) {
        selection.failed = true;
        selection.newestActionScreenshotId =
          block.actions?.find((action) => action.screenshot_artifact_id)
            ?.screenshot_artifact_id ?? null;
      }
      return selection;
    }
    if (isObserverThought(activeItem)) {
      return { kind: "thought", thoughtId: activeItem.thought_id };
    }
    return null;
  }, [activeItem, timeline, activeIteration]);

  const hasScreenshotFrame = useMemo(
    () =>
      frames.some(
        (frame) =>
          frame.screenshotArtifactId != null ||
          (frame.stepId != null && frame.actionOrder != null),
      ),
    [frames],
  );
  const selectedBlock = useMemo(() => {
    if (!withBlockResult) return null;
    if (isWorkflowRunBlock(activeItem)) return activeItem;
    if (!isAction(activeItem)) return null;
    // The error in the code of a block without a browser is listed as an action, and has no screenshot.
    const block = findBlockSurroundingAction(
      timeline ?? [],
      activeItem.action_id,
    );
    return block && paneOf(block, definitionOf(block, workflowRun)) === "result"
      ? block
      : null;
  }, [activeItem, timeline, withBlockResult, workflowRun]);
  const pane =
    selectedBlock &&
    paneOf(selectedBlock, definitionOf(selectedBlock, workflowRun));
  // A selected block or thought offers Screenshots only once its artifacts resolve
  // to one (the same lookup the hero renders); otherwise the pill opens nothing.
  const { screenshot: selectionScreenshot, isLoading: selectionLoading } =
    useHeroScreenshot(
      heroSelection?.kind === "action" ||
        (pane === "result" && activeIteration === null)
        ? null
        : heroSelection,
      executing,
    );
  const hasSelectionScreenshot = Boolean(
    selectionScreenshot && !selectionScreenshot.archived,
  );

  const blockView = useBlockView(selectedBlock, timeline, workflowRun);
  const firstFile = blockView?.pages[0]?.path ?? null;
  const { data: filePages, isPending: filePagesPending } =
    useFilePages(firstFile);
  const blockResult = useMemo<BlockInPane | null>(() => {
    if (!selectedBlock) return null;
    const pages = !firstFile
      ? "none"
      : filePagesPending
        ? "loading"
        : filePages?.pages[0]?.pages.length
          ? "drawn"
          : "none";
    // A pinned iteration of a loop shows the page that this iteration ended on.
    const showsBrowser =
      pane === "browser" ||
      (pane === "pages" && pages === "none") ||
      activeIteration !== null;
    const hasRecording = recordingUrls.length > 0;
    // A sentence alone says less than the recording that the pane shows without a screenshot.
    const onlySentence =
      blockView !== null &&
      blockView.given.length + blockView.made.length === 0;
    if (
      showsBrowser &&
      (selectionLoading ||
        hasSelectionScreenshot ||
        (hasRecording && onlySentence))
    ) {
      return null;
    }
    return blockView || pane === "result"
      ? { block: selectedBlock, view: blockView, pages, runOver: finalized }
      : null;
  }, [
    activeIteration,
    blockView,
    filePages,
    filePagesPending,
    finalized,
    firstFile,
    hasSelectionScreenshot,
    pane,
    recordingUrls,
    selectedBlock,
    selectionLoading,
  ]);

  const hasScreenshots =
    blockResult !== null ||
    (heroSelection?.kind === "block" || heroSelection?.kind === "thought"
      ? hasSelectionScreenshot
      : hasScreenshotFrame || hasActionScreenshot(heroSelection));
  const screenshotsPending =
    !hasScreenshots &&
    (selectionLoading || (timelineFetching && timeline === undefined));

  return {
    workflowRun,
    timeline,
    running,
    executing,
    failed,
    finalized,
    provisioning,
    isPaused,
    recordingUrls,
    recordingArchived: workflowRun?.recording_archived ?? false,
    hasScreenshots,
    screenshotsPending,
    scrubbing,
    heroSelection,
    blockResult,
  };
}
