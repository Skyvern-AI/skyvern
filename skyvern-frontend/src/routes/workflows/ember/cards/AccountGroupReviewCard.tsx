import { useId, useState, type ReactNode } from "react";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { cn } from "@/util/utils";
import type {
  AccountGroupCancelReview,
  AccountGroupResumeReview,
  AccountGroupOutcome,
  AccountGroupReview,
  RunCostFacts,
} from "../emberTypes";
import type { TurnNarrativeState } from "../narrativeState";
import { AttentionTray } from "./AttentionTray";
import { DiffCard } from "./DiffCard";

const PRIOR_EFFECT: Partial<Record<AccountGroupOutcome, string>> = {
  completed: "already completed last time",
  unknown: "may have acted last time",
  pending: "waiting in another group",
  in_progress: "running in another group",
};

function plural(count: number, noun: string): string {
  return count === 1 ? `1 ${noun}` : `${count} ${noun}s`;
}

function inputText(value: unknown): string {
  return typeof value === "string" ? value : JSON.stringify(value);
}

type ReviewCardProps = {
  review: AccountGroupReview;
  disabled: boolean;
  lockReason: string | null;
  collapsed: boolean;
  onCollapsedChange: (collapsed: boolean) => void;
  onApprove: (credentialIds: string[]) => void;
  onDecline: () => void;
  upNext?: string | null;
  draftTurn?: TurnNarrativeState | null;
};

export function AccountGroupReviewCard(props: ReviewCardProps) {
  return props.review.single_run ? (
    <SingleRunReviewCard {...props} />
  ) : (
    <GroupReviewCard {...props} />
  );
}

function ReviewActions({
  disabled,
  lockReason,
  approveDisabled,
  approveLabel,
  onApprove,
  onDecline,
}: {
  disabled: boolean;
  lockReason: string | null;
  approveDisabled: boolean;
  approveLabel: string;
  onApprove: () => void;
  onDecline: () => void;
}) {
  return (
    <div
      className="flex shrink-0 flex-wrap items-center gap-2 border-t border-border px-3 py-1.5"
      title={lockReason ?? undefined}
    >
      <Button
        size="sm"
        className="h-7"
        disabled={disabled || approveDisabled}
        onClick={onApprove}
      >
        {approveLabel}
      </Button>
      <Button
        size="sm"
        variant="ghost"
        className="h-7"
        disabled={disabled}
        onClick={onDecline}
      >
        Decline
      </Button>
      {lockReason ? (
        <span className="min-w-0 truncate text-[11px] text-muted-foreground">
          {lockReason}
        </span>
      ) : null}
    </div>
  );
}

function InputList({ inputs }: { inputs: Record<string, unknown> }) {
  const entries = Object.entries(inputs);
  return entries.length > 0 ? (
    <dl className="grid grid-cols-[auto,1fr] gap-x-2 gap-y-0.5">
      {entries.map(([key, value]) => (
        <div key={key} className="contents">
          <dt className="text-muted-foreground">{key}</dt>
          <dd className="break-words">{inputText(value)}</dd>
        </div>
      ))}
    </dl>
  ) : null;
}

function credits(count: number): string {
  return count === 1 ? "1 credit" : `${count.toLocaleString()} credits`;
}

export function RunCostFactList({
  cost,
  basedOnInputs,
  runs,
  receipt = false,
  testedRunId,
  testedRunLinkedAbove = false,
  className,
}: {
  cost?: RunCostFacts | null;
  basedOnInputs?: Record<string, unknown> | null;
  runs?: number;
  receipt?: boolean;
  testedRunId?: string | null;
  testedRunLinkedAbove?: boolean;
  className?: string;
}) {
  const headingId = useId();
  if (!cost) return null;
  // The server leaves out every number when the account's credits are not tracked.
  const count =
    cost.runs_to_start == null || runs === 0
      ? null
      : (runs ?? cost.runs_to_start);
  const isTestedRun =
    cost.based_on_run_id != null && cost.based_on_run_id === testedRunId;
  const basedOnText = isTestedRun ? "the test run" : "the latest run";
  const facts: [string, ReactNode][] = [];
  if (count != null) {
    facts.push([receipt ? "Runs approved" : "Runs to start", String(count)]);
  }
  if (cost.based_on_run_id) {
    facts.push([
      "Based on",
      isTestedRun && testedRunLinkedAbove ? (
        basedOnText
      ) : (
        <a
          className="underline-offset-2 hover:underline"
          href={`/runs/${cost.based_on_run_id}`}
          target="_blank"
          rel="noreferrer"
        >
          {basedOnText}
          <span className="sr-only"> (opens in new tab)</span>
        </a>
      ),
    ]);
  }
  if (cost.based_on_run_id && cost.based_on_credits != null) {
    facts.push(["That run used", credits(cost.based_on_credits)]);
  }
  if (
    cost.based_on_run_id &&
    cost.blocks_completed != null &&
    cost.blocks_total != null
  ) {
    facts.push([
      "Blocks it completed",
      `${cost.blocks_completed} of ${cost.blocks_total}`,
    ]);
  }
  if (cost.based_on_run_id && basedOnInputs) {
    facts.push(["Its inputs", <InputList inputs={basedOnInputs} />]);
  }
  if (
    cost.estimate_from_one_run != null &&
    cost.based_on_credits != null &&
    count != null
  ) {
    facts.push([
      receipt ? "Estimate at review" : "Estimate",
      `${credits(count * cost.based_on_credits)} (estimate from one run)`,
    ]);
  }
  if (cost.balance_credits != null) {
    facts.push([
      receipt ? "Balance at review" : "Balance",
      credits(cost.balance_credits),
    ]);
  }
  if (cost.credits_note) facts.push(["Credits", cost.credits_note]);
  if (cost.stop_rule) facts.push(["What stops spending", cost.stop_rule]);
  return facts.length > 0 ? (
    <div
      role="group"
      aria-labelledby={headingId}
      className={cn("flex flex-col gap-1", className)}
    >
      <p id={headingId} className="text-muted-foreground">
        Cost
      </p>
      <dl className="grid grid-cols-[auto,1fr] gap-x-2 gap-y-0.5">
        {facts.map(([label, value]) => (
          <div key={label} className="contents">
            <dt className="text-muted-foreground">{label}</dt>
            <dd className="break-words">{value}</dd>
          </div>
        ))}
      </dl>
    </div>
  ) : null;
}

function SingleRunReviewCard({
  review,
  disabled,
  lockReason,
  collapsed,
  onCollapsedChange,
  onApprove,
  onDecline,
  upNext,
  draftTurn,
}: ReviewCardProps) {
  const titleId = useId();
  const [showChanges, setShowChanges] = useState(false);
  const savesDraft = Boolean(review.saves_draft);
  return (
    <AttentionTray
      aria-label="Run review"
      aria-describedby={titleId}
      title={
        savesDraft
          ? "Saves this draft as a new version, then starts the run"
          : "Review the run before it starts"
      }
      titleId={titleId}
      wrapTitle
      collapsedTitle="Ember is waiting on your review of a run"
      collapsed={collapsed}
      onCollapsedChange={onCollapsedChange}
      minimizeLabel="Minimize run review"
      upNext={upNext}
    >
      <div className="flex min-h-0 flex-col gap-2 overflow-y-auto px-3 pb-2.5 pt-1 text-xs">
        <p className="whitespace-pre-wrap break-words text-[13.5px] font-medium leading-relaxed">
          {review.action_summary}
        </p>
        {savesDraft ? (
          <>
            <p className="text-muted-foreground">
              {review.workflow_title} · saved as a new version · one real run of
              that version. It keeps running after Ember replies.
            </p>
            <p className="flex flex-wrap items-center gap-x-2 text-muted-foreground">
              {review.draft_tested && review.tested_workflow_run_id ? (
                <a
                  className="underline-offset-2 hover:underline"
                  href={`/runs/${review.tested_workflow_run_id}`}
                  target="_blank"
                  rel="noreferrer"
                >
                  Tested in a test run
                  <span className="sr-only"> (opens in new tab)</span>
                </a>
              ) : review.draft_tested ? (
                <span>Tested in a test run</span>
              ) : (
                <span>This draft has not been tested.</span>
              )}
              {draftTurn ? (
                <button
                  type="button"
                  className="underline underline-offset-2"
                  aria-expanded={showChanges}
                  onClick={() => setShowChanges((open) => !open)}
                >
                  {showChanges ? "Hide changes" : "Show changes"}
                </button>
              ) : null}
            </p>
            {showChanges && draftTurn ? (
              <DiffCard turn={draftTurn} pendingProposal />
            ) : null}
          </>
        ) : (
          <p className="text-muted-foreground">
            {review.workflow_title} · version {review.version} · one real run of
            the saved workflow. It keeps running after Ember replies.
          </p>
        )}
        <InputList inputs={review.common_inputs} />
        {review.rows.length > 0 ? (
          <div className="flex flex-col gap-1">
            <p className="text-muted-foreground">Signs in with</p>
            <dl className="grid grid-cols-[auto,1fr] gap-x-2 gap-y-0.5">
              {review.rows.map((row) => (
                <div
                  key={row.parameter_key ?? row.credential_id}
                  className="contents"
                >
                  <dt className="text-muted-foreground">
                    {row.parameter_key ?? "credential"}
                  </dt>
                  <dd className="break-words">{row.label}</dd>
                </div>
              ))}
            </dl>
          </div>
        ) : null}
        <RunCostFactList
          cost={review.cost}
          basedOnInputs={review.based_on_inputs}
          testedRunId={review.tested_workflow_run_id}
          testedRunLinkedAbove={savesDraft}
        />
        <p className="text-muted-foreground">
          {savesDraft
            ? "Approving saves the draft as a new version, as Accept does, then runs it the same way pressing Run does, with the logins it's set up to use."
            : "This runs the saved workflow the same way pressing Run does, with the logins it's set up to use."}
        </p>
      </div>
      <ReviewActions
        disabled={disabled}
        lockReason={lockReason}
        approveDisabled={false}
        approveLabel={savesDraft ? "Save and run" : "Run once"}
        onApprove={() => onApprove(review.rows.map((row) => row.credential_id))}
        onDecline={onDecline}
      />
    </AttentionTray>
  );
}

function GroupReviewCard({
  review,
  disabled,
  lockReason,
  collapsed,
  onCollapsedChange,
  onApprove,
  onDecline,
  upNext,
}: ReviewCardProps) {
  const titleId = useId();
  const rowGroup = Boolean(review.row_group);
  const [showRows, setShowRows] = useState(!rowGroup);
  const [checked, setChecked] = useState(
    () =>
      new Set(
        review.rows
          .filter((row) => row.preselected)
          .map((row) => row.credential_id),
      ),
  );
  const toggle = (credentialId: string) =>
    setChecked((current) => {
      const next = new Set(current);
      if (!next.delete(credentialId)) next.add(credentialId);
      return next;
    });
  const approved = review.rows
    .map((row) => row.credential_id)
    .filter((credentialId) => checked.has(credentialId));
  const unchecked = review.rows.length - approved.length;
  const ranBefore = review.rows.filter(
    (row) =>
      row.prior_outcome === "completed" ||
      row.prior_outcome === "unknown" ||
      row.prior_outcome === "failed",
  ).length;
  const inAnotherGroup = review.rows.filter(
    (row) =>
      row.prior_outcome === "pending" || row.prior_outcome === "in_progress",
  ).length;
  const atOnce = review.max_concurrency ?? 1;

  return (
    <AttentionTray
      aria-label={rowGroup ? "Runs review" : "Account review"}
      aria-describedby={titleId}
      title={
        rowGroup
          ? "Review the runs before any start"
          : "Review the accounts before anything runs"
      }
      titleId={titleId}
      wrapTitle
      collapsedTitle={`Ember is waiting on your review of ${plural(review.rows.length, rowGroup ? "run" : "account")}`}
      collapsed={collapsed}
      onCollapsedChange={onCollapsedChange}
      minimizeLabel={
        rowGroup ? "Minimize runs review" : "Minimize account review"
      }
      upNext={upNext}
    >
      <div className="flex min-h-0 flex-col gap-2 overflow-y-auto px-3 pb-2.5 pt-1 text-xs">
        <p className="whitespace-pre-wrap break-words text-[13.5px] font-medium leading-relaxed">
          {review.action_summary}
        </p>
        {rowGroup ? (
          <p className="text-muted-foreground">
            {review.workflow_title} · version {review.version} ·{" "}
            {plural(review.rows.length, "run")}, one per row,{" "}
            {atOnce === 1 ? "one at a time" : `${atOnce} at a time`}, each in a
            fresh browser with that row's inputs. Runs keep going after Ember
            replies.
          </p>
        ) : (
          <p className="text-muted-foreground">
            {review.workflow_title} · version {review.version} · runs one
            account at a time, each in a fresh browser, using the account's
            saved login as it is when that run starts
          </p>
        )}
        {!rowGroup && review.credential_parameter_used_by?.length === 0 ? (
          <p className="text-amber-700 dark:text-yellow-400">
            No step of this workflow lists {review.credential_parameter_key}, so
            each run may not sign in as its own account.
          </p>
        ) : null}
        {rowGroup || review.clean_group_run_id ? null : (
          <p className="text-amber-700 dark:text-yellow-400">
            This version has not yet completed cleanly in a group for any
            selected account.
          </p>
        )}
        <InputList inputs={review.common_inputs} />
        {rowGroup ? (
          <div className="flex flex-wrap items-baseline gap-x-2">
            <span>
              {[
                plural(review.rows.length, "run"),
                unchecked > 0 ? `${unchecked} unchecked` : null,
                ranBefore > 0 ? `${ranBefore} ran before` : null,
                inAnotherGroup > 0
                  ? `${inAnotherGroup} in another group`
                  : null,
              ]
                .filter(Boolean)
                .join(" · ")}
            </span>
            <button
              type="button"
              className="underline underline-offset-2"
              aria-expanded={showRows}
              onClick={() => setShowRows((open) => !open)}
            >
              {showRows ? "Hide runs" : "Show runs"}
            </button>
          </div>
        ) : null}
        {rowGroup && showRows ? (
          <p className="text-muted-foreground">
            Inputs a row leaves out use the workflow's saved values.
          </p>
        ) : null}
        <ul className={cn("flex flex-col gap-1", !showRows && "hidden")}>
          {review.rows.map((row) => {
            const warning = row.prior_outcome
              ? PRIOR_EFFECT[row.prior_outcome]
              : undefined;
            return (
              <li key={row.credential_id}>
                <label
                  className={cn(
                    "flex cursor-pointer items-start gap-2",
                    disabled && "cursor-not-allowed opacity-60",
                  )}
                >
                  <Checkbox
                    className="mt-0.5"
                    disabled={disabled}
                    checked={checked.has(row.credential_id)}
                    onCheckedChange={() => toggle(row.credential_id)}
                  />
                  {rowGroup ? (
                    <div className="min-w-0 break-words">
                      {Object.keys(row.inputs ?? {}).length > 0 ? (
                        <InputList inputs={row.inputs ?? {}} />
                      ) : (
                        row.label
                      )}
                      {warning ? (
                        <div className="text-amber-700 dark:text-yellow-400">
                          {warning}
                        </div>
                      ) : null}
                    </div>
                  ) : (
                    <span className="min-w-0 break-words">
                      {row.label}
                      {warning ? (
                        <span className="text-amber-700 dark:text-yellow-400">
                          {" "}
                          · {warning}
                        </span>
                      ) : null}
                    </span>
                  )}
                </label>
              </li>
            );
          })}
        </ul>
        <RunCostFactList
          cost={review.cost}
          basedOnInputs={review.based_on_inputs}
          runs={approved.length}
        />
      </div>
      <ReviewActions
        disabled={disabled}
        lockReason={lockReason}
        approveDisabled={approved.length === 0}
        approveLabel={`Approve ${plural(approved.length, "run")}`}
        onApprove={() => onApprove(approved)}
        onDecline={onDecline}
      />
    </AttentionTray>
  );
}

export function AccountGroupCancelCard({
  review,
  disabled,
  lockReason,
  collapsed,
  onCollapsedChange,
  onDecide,
  upNext,
}: {
  review: AccountGroupCancelReview;
  disabled: boolean;
  lockReason: string | null;
  collapsed: boolean;
  onCollapsedChange: (collapsed: boolean) => void;
  onDecide: (approved: boolean) => void;
  upNext?: string | null;
}) {
  const titleId = useId();
  const count = review.unfinished_count ?? review.unfinished_rows.length;
  const unlisted = count - review.unfinished_rows.length;
  return (
    <AttentionTray
      aria-label="Cancel review"
      aria-describedby={titleId}
      title={`Stop ${plural(count, "run")} that ${count === 1 ? "has" : "have"} not finished?`}
      titleId={titleId}
      wrapTitle
      collapsedTitle={`Ember is waiting on your answer about stopping ${plural(count, "run")}`}
      collapsed={collapsed}
      onCollapsedChange={onCollapsedChange}
      minimizeLabel="Minimize cancel review"
      upNext={upNext}
    >
      <div className="flex min-h-0 flex-col gap-2 overflow-y-auto px-3 pb-2.5 pt-1 text-xs">
        <p className="text-muted-foreground">
          {unlisted > 0
            ? "Stopping cancels every run of this group that has not finished."
            : "Stopping cancels every run listed here."}{" "}
          A run already in progress may have acted before it stops. Finished
          runs keep their results.
        </p>
        <ul className="flex flex-col gap-1">
          {review.unfinished_rows.map((row) => (
            <li key={row.credential_id} className="break-words">
              {row.label}
              <span className="text-muted-foreground">
                {" "}
                · {row.outcome === "in_progress" ? "running" : "waiting"}
              </span>
            </li>
          ))}
          {unlisted > 0 ? (
            <li className="text-muted-foreground">
              and {plural(unlisted, "more run")}
            </li>
          ) : null}
        </ul>
      </div>
      <div
        className="flex shrink-0 flex-wrap items-center gap-2 border-t border-border px-3 py-1.5"
        title={lockReason ?? undefined}
      >
        <Button
          size="sm"
          variant="destructive"
          className="h-7"
          disabled={disabled}
          onClick={() => onDecide(true)}
        >
          Stop {plural(count, "run")}
        </Button>
        <Button
          size="sm"
          variant="ghost"
          className="h-7"
          disabled={disabled}
          onClick={() => onDecide(false)}
        >
          Keep running
        </Button>
        {lockReason ? (
          <span className="min-w-0 truncate text-[11px] text-muted-foreground">
            {lockReason}
          </span>
        ) : null}
      </div>
    </AttentionTray>
  );
}

export function AccountGroupResumeCard({
  review,
  disabled,
  lockReason,
  collapsed,
  onCollapsedChange,
  onDecide,
  upNext,
}: {
  review: AccountGroupResumeReview;
  disabled: boolean;
  lockReason: string | null;
  collapsed: boolean;
  onCollapsedChange: (collapsed: boolean) => void;
  onDecide: (approved: boolean) => void;
  upNext?: string | null;
}) {
  const titleId = useId();
  const count = review.pending_count;
  const versionChanged =
    review.start_version !== null && review.start_version !== review.version;
  return (
    <AttentionTray
      aria-label="Resume review"
      aria-describedby={titleId}
      title={`Resume ${plural(count, "held run")} on version ${review.version}?`}
      titleId={titleId}
      wrapTitle
      collapsedTitle={`Ember is waiting on your answer about resuming ${plural(count, "run")}`}
      collapsed={collapsed}
      onCollapsedChange={onCollapsedChange}
      minimizeLabel="Minimize resume review"
      upNext={upNext}
    >
      <div className="flex min-h-0 flex-col gap-2 overflow-y-auto px-3 pb-2.5 pt-1 text-xs">
        <p className="text-muted-foreground">
          The group's unstarted runs resume on the saved workflow, version{" "}
          {review.version}, with the inputs they were given.
        </p>
        {versionChanged ? (
          <p className="text-amber-700 dark:text-yellow-400">
            The group started on version {review.start_version}, so the
            remaining runs use a different version than the runs that already
            ran.
          </p>
        ) : null}
      </div>
      <div
        className="flex shrink-0 flex-wrap items-center gap-2 border-t border-border px-3 py-1.5"
        title={lockReason ?? undefined}
      >
        <Button
          size="sm"
          className="h-7"
          disabled={disabled}
          onClick={() => onDecide(true)}
        >
          Resume {plural(count, "run")}
        </Button>
        <Button
          size="sm"
          variant="ghost"
          className="h-7"
          disabled={disabled}
          onClick={() => onDecide(false)}
        >
          Keep held
        </Button>
        {lockReason ? (
          <span className="min-w-0 truncate text-[11px] text-muted-foreground">
            {lockReason}
          </span>
        ) : null}
      </div>
    </AttentionTray>
  );
}
