import {
  getRunAttempt,
  getRunAttemptKey,
  runIsRetryWaiting,
  runIsExecuting,
  runIsLogicallyFinal,
} from "@/routes/workflows/workflowRun/runRetryState";
import { statusIsNotFinalized } from "@/routes/tasks/types";
import { ActionsApiResponse, Status as WorkflowRunStatus } from "@/api/types";
import { AspectRatio } from "@/components/ui/aspect-ratio";
import { BrowserSessionStream } from "@/routes/browserSessions/BrowserSessionStream";
import { ActionScreenshot } from "@/routes/tasks/detail/ActionScreenshot";
import { useWorkflowRunWithWorkflowQuery } from "../hooks/useWorkflowRunWithWorkflowQuery";
import { useWorkflowRunTimelineQuery } from "../hooks/useWorkflowRunTimelineQuery";
import {
  isAction,
  isObserverThought,
  isWorkflowRunBlock,
  ObserverThought,
  WorkflowRunBlock,
} from "../types/workflowRunTypes";
import { ObserverThoughtScreenshot } from "./ObserverThoughtScreenshot";
import { WorkflowRunBlockScreenshot } from "./WorkflowRunBlockScreenshot";
import { WorkflowRunStream } from "./WorkflowRunStream";
import { useSearchParams } from "react-router-dom";
import {
  filterTimelineToAttempt,
  findActiveItem,
  findTimelineBlock,
  parseActiveIterationParam,
  resolveScreenshotBlockId,
} from "./workflowTimelineUtils";
import { Skeleton } from "@/components/ui/skeleton";
import { useExternalBrowserSession } from "@/hooks/useExternalBrowserSession";
import {
  EXTERNAL_BROWSER_DIAGNOSTIC,
  STREAM_STARTING_DIAGNOSTIC,
  StreamStatusPanel,
} from "@/routes/streaming/StreamDiagnostics";
import { RunHealChip } from "./RunHealChip";
import { RunReliabilityUplink } from "./RunReliabilityUplink";

export type ActionItem = {
  block: WorkflowRunBlock;
  action: ActionsApiResponse;
};

export type WorkflowRunOverviewActiveElement =
  | ActionsApiResponse
  | ObserverThought
  | WorkflowRunBlock
  | "stream"
  | null;

function WorkflowRunOverview() {
  const { data: workflowRun } = useWorkflowRunWithWorkflowQuery();
  return (
    <WorkflowRunOverviewAttempt
      key={workflowRun ? getRunAttemptKey(workflowRun) : "loading"}
    />
  );
}

function WorkflowRunOverviewAttempt() {
  const [searchParams] = useSearchParams();
  const active = searchParams.get("active");
  const iterationParam = searchParams.get("iteration");
  const activeIteration = parseActiveIterationParam(iterationParam);
  const {
    data: workflowRun,
    isLoading: workflowRunIsLoading,
    isPlaceholderData: runIsWithheld,
  } = useWorkflowRunWithWorkflowQuery();

  const { data: workflowRunTimeline, isLoading: workflowRunTimelineIsLoading } =
    useWorkflowRunTimelineQuery();

  const workflowRunId = workflowRun?.workflow_run_id;

  const browserSessionId = workflowRun?.browser_session_id;
  const { isExternal, isLookupPending } =
    useExternalBrowserSession(browserSessionId);

  if (workflowRunIsLoading || workflowRunTimelineIsLoading || runIsWithheld) {
    return (
      <AspectRatio ratio={16 / 9}>
        <Skeleton className="h-full w-full" />
      </AspectRatio>
    );
  }

  if (!workflowRun) {
    return null;
  }

  const retryWaiting = runIsRetryWaiting(workflowRun);
  if (retryWaiting && (active === null || active === "stream")) {
    return (
      <AspectRatio ratio={16 / 9}>
        <div className="flex h-full items-center justify-center">
          Retry pending. The live view reconnects when the next attempt starts.
        </div>
      </AspectRatio>
    );
  }

  if (typeof workflowRunTimeline === "undefined") {
    return null;
  }

  const workflowRunIsFinalized = runIsLogicallyFinal(workflowRun);
  const finallyBlockLabel =
    workflowRun.workflow?.workflow_definition?.finally_block_label ?? null;
  const selection = findActiveItem(
    active === null
      ? filterTimelineToAttempt(
          workflowRunTimeline,
          workflowRun?.attempts ?? [],
          getRunAttempt(workflowRun),
        )
      : workflowRunTimeline,
    active,
    workflowRunIsFinalized,
    finallyBlockLabel,
  );

  const isPaused =
    workflowRun && workflowRun.status === WorkflowRunStatus.Paused;

  const wantsSessionStream = !!(
    browserSessionId &&
    (runIsExecuting(workflowRun) || isPaused) &&
    (selection === "stream" ||
      (isWorkflowRunBlock(selection) &&
        selection.block_type === "human_interaction"))
  );

  const shouldShowExternalPanel = isExternal && wantsSessionStream;
  // Mounting before the session answers would open a socket an external session refuses.
  const isSessionLookupPending = wantsSessionStream && isLookupPending;
  const shouldShowSessionStream =
    wantsSessionStream && !isSessionLookupPending && !isExternal;

  const isStreamActive =
    shouldShowSessionStream ||
    shouldShowExternalPanel ||
    isSessionLookupPending ||
    selection === "stream";

  return (
    <AspectRatio ratio={16 / 9}>
      <div className="relative h-full w-full">
        <div className="absolute left-2 top-2 z-20 flex flex-col gap-1">
          <RunHealChip workflowRunId={workflowRunId} />
          <RunReliabilityUplink workflowRunId={workflowRunId} />
        </div>
        {/* The per-run stream is fed only by display capture on the worker, which stops as soon
            as a run has a browser_session_id — so a session-backed run streams the session. */}
        {shouldShowSessionStream && (
          <BrowserSessionStream
            key={browserSessionId}
            browserSessionId={browserSessionId!}
            interactive={isPaused}
            showControlButtons={isPaused}
            showConsole={isPaused}
            centered
          />
        )}
        {shouldShowExternalPanel && (
          <StreamStatusPanel diagnostic={EXTERNAL_BROWSER_DIAGNOSTIC} />
        )}
        {isSessionLookupPending && (
          <StreamStatusPanel diagnostic={STREAM_STARTING_DIAGNOSTIC} />
        )}
        {!wantsSessionStream && selection === "stream" && (
          <WorkflowRunStream
            interactive={isPaused}
            showControlButtons={isPaused}
            showConsole={isPaused}
          />
        )}
        {!isStreamActive && isAction(selection) && (
          <ActionScreenshot
            artifactId={selection.screenshot_artifact_id ?? undefined}
            index={selection.action_order ?? 0}
            stepId={selection.step_id ?? ""}
          />
        )}
        {isWorkflowRunBlock(selection) &&
          !isStreamActive &&
          (() => {
            // A container selection (loop/conditional) resolves to a descendant leaf, so read the
            // leaf's type rather than the container's so a nested code block is treated as one.
            const screenshotBlockId = resolveScreenshotBlockId(
              workflowRunTimeline,
              selection,
              activeIteration,
            );
            const screenshotBlockType =
              findTimelineBlock(workflowRunTimeline, screenshotBlockId)
                ?.block_type ?? selection.block_type;
            return (
              <WorkflowRunBlockScreenshot
                workflowRunBlockId={screenshotBlockId}
                blockType={screenshotBlockType}
                running={statusIsNotFinalized(workflowRun)}
              />
            );
          })()}
        {isObserverThought(selection) && (
          <ObserverThoughtScreenshot observerThoughtId={selection.thought_id} />
        )}
      </div>
    </AspectRatio>
  );
}

export { WorkflowRunOverview };
