import { Fragment, type ReactNode } from "react";
import { Link } from "react-router-dom";

import {
  Status,
  type WorkflowRunStatusApiResponseWithWorkflow,
} from "@/api/types";
import { StatusBadge } from "@/components/StatusBadge";
import { useBrowserProfileQuery } from "@/routes/browserProfiles/hooks/useBrowserProfileQuery";
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import { runIsLogicallyFinal } from "@/routes/workflows/workflowRun/runRetryState";
import { WorkflowRunAttemptChip } from "@/components/WorkflowRunAttemptChip";
import {
  countActionsInTimeline,
  type WorkflowRunTimelineItem,
} from "@/routes/workflows/types/workflowRunTypes";
import { compactLocalDateTime } from "@/util/timeFormat";
import { useFeatureFlag } from "@/hooks/useFeatureFlag";
import { WORKFLOW_INTEGRATION_UPDATES_ENABLED_FLAG } from "@/util/featureFlags";

import { formatElapsed, formatRunTimesTooltip } from "../runProjections";

type RunSummaryStripProps = {
  workflowRun: WorkflowRunStatusApiResponseWithWorkflow;
  timeline?: Array<WorkflowRunTimelineItem>;
  // Ticking elapsed while the run is live; null once finalized, when the strip
  // computes the duration from the run's own endpoints instead.
  liveElapsed: string | null;
  statusUnavailable?: boolean;
  // Controls pinned to the right end (the run feedback), outside the wrap.
  trailing?: ReactNode;
};

/**
 * The Timeline view's header line: status, then created · duration · credits
 * · actions. The trailing controls never move when the facts wrap.
 */
export function RunSummaryStrip({
  workflowRun,
  timeline,
  liveElapsed,
  statusUnavailable = false,
  trailing,
}: RunSummaryStripProps) {
  const startedBy = useFeatureFlag(WORKFLOW_INTEGRATION_UPDATES_ENABLED_FLAG)
    ? workflowRun.started_by
    : null;
  const finalized = runIsLogicallyFinal(workflowRun);
  const ranFor =
    finalized && workflowRun.started_at && workflowRun.finished_at
      ? formatElapsed(workflowRun.started_at, workflowRun.finished_at)
      : null;
  const duration = ranFor ?? liveElapsed;
  const credits =
    (workflowRun.credits_used ?? 0) + (workflowRun.cached_credits_used ?? 0);
  const actionCount = timeline ? countActionsInTimeline(timeline) : 0;
  const dateChips = duration
    ? []
    : [
        workflowRun.started_at
          ? `Started ${compactLocalDateTime(workflowRun.started_at)}`
          : null,
        finalized && workflowRun.finished_at
          ? `Finished ${compactLocalDateTime(workflowRun.finished_at)}`
          : null,
      ].filter((chip): chip is string => Boolean(chip));
  // failure_category is untyped JSON on the backend, so guard each entry at runtime.
  const failureEntries = Array.isArray(workflowRun.failure_category)
    ? workflowRun.failure_category
    : [];
  const signedOutProfileId = failureEntries.some(
    (entry) => entry?.reason_code === "saved_profile_signed_out",
  )
    ? workflowRun.browser_profile_id
    : null;
  // Reasons lack session source, so use a general session-list link, not a create CTA.
  const browserSessionEnded = failureEntries.some(
    (entry) =>
      entry?.reason_code === "browser_session_expired_before_run" ||
      entry?.reason_code === "browser_session_closed" ||
      entry?.reason_code === "browser_session_startup_timeout",
  );
  // A run keeps its profile id after the profile is deleted, and the Refresh
  // dialog cannot open for a deleted profile. Cached data stays successful
  // until a refetch fails, so only a settled lookup from this visit counts.
  const signedOutProfile = useBrowserProfileQuery(
    signedOutProfileId ?? undefined,
    { retry: false, staleTime: 0 },
  );

  return (
    <div className="flex shrink-0 items-start gap-2 [container-name:status] [container-type:inline-size]">
      <div className="flex min-w-0 flex-1 flex-wrap items-center gap-x-3 gap-y-2 text-xs">
        {!statusUnavailable ? (
          <StatusBadge status={workflowRun.status} collapsible />
        ) : null}
        {!statusUnavailable ? (
          <WorkflowRunAttemptChip
            attempt={workflowRun.attempt}
            retryPending={workflowRun.retry_pending}
            nextAttemptAt={workflowRun.next_attempt_at}
          />
        ) : null}
        {!statusUnavailable &&
        workflowRun.status === Status.Queued &&
        workflowRun.queued_reason ? (
          <span className="text-muted-foreground">
            {workflowRun.queued_reason}
          </span>
        ) : null}
        {!statusUnavailable && browserSessionEnded ? (
          <Link
            to="/browser-sessions"
            className="whitespace-nowrap text-blue-700 hover:underline dark:text-blue-400 dark:hover:text-blue-300"
          >
            Review browser sessions
          </Link>
        ) : null}
        {!statusUnavailable &&
        signedOutProfileId &&
        signedOutProfile.isSuccess &&
        signedOutProfile.isFetchedAfterMount &&
        !signedOutProfile.isFetching ? (
          <Link
            to={`/browser-profiles/${signedOutProfileId}?refresh=1`}
            className="whitespace-nowrap text-blue-700 hover:underline dark:text-blue-400 dark:hover:text-blue-300"
          >
            Sign in again to refresh
          </Link>
        ) : null}
        <span className="flex min-w-0 flex-wrap items-center gap-x-1.5 text-muted-foreground">
          {workflowRun.created_at ? (
            <span className="whitespace-nowrap">
              {compactLocalDateTime(workflowRun.created_at)}
            </span>
          ) : null}
          {duration ? (
            <>
              {workflowRun.created_at ? (
                <span aria-hidden="true">·</span>
              ) : null}
              <Tooltip>
                <TooltipTrigger asChild>
                  {/* tabIndex keeps the breakdown reachable from the keyboard —
                      the chip is plain text, not a control. */}
                  <span
                    tabIndex={0}
                    className="cursor-default whitespace-nowrap tabular-nums outline-none focus-visible:ring-1 focus-visible:ring-ring"
                  >
                    {duration}
                  </span>
                </TooltipTrigger>
                <TooltipContent side="bottom" className="text-left">
                  {formatRunTimesTooltip(workflowRun)}
                </TooltipContent>
              </Tooltip>
            </>
          ) : (
            dateChips.map((chip, index) => (
              <Fragment key={chip}>
                {workflowRun.created_at || index > 0 ? (
                  <span aria-hidden="true">·</span>
                ) : null}
                <span className="whitespace-nowrap">{chip}</span>
              </Fragment>
            ))
          )}
          {credits > 0 ? (
            <>
              <span aria-hidden="true">·</span>
              <span
                className="whitespace-nowrap tabular-nums"
                title="Credits consumed by this run (live + cached)"
              >
                {credits.toLocaleString()} credits
              </span>
            </>
          ) : null}
          {actionCount > 0 ? (
            <>
              <span aria-hidden="true">·</span>
              <span className="whitespace-nowrap tabular-nums">
                {actionCount} {actionCount === 1 ? "action" : "actions"}
              </span>
            </>
          ) : null}
        </span>
        {startedBy ? (
          <span className="min-w-0 basis-full truncate text-muted-foreground">
            Started by{" "}
            <span className="text-foreground">{startedBy.title}</span>
            {startedBy.detail ? ` · ${startedBy.detail}` : null}
          </span>
        ) : null}
      </div>
      {trailing ? (
        <div className="flex shrink-0 items-center">{trailing}</div>
      ) : null}
    </div>
  );
}
