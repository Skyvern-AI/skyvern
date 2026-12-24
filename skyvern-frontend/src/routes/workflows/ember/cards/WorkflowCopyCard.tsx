import { QuestionMarkCircledIcon } from "@radix-ui/react-icons";
import { useId } from "react";
import { Button } from "@/components/ui/button";
import { cn } from "@/util/utils";
import { useWorkflowHasChangesStore } from "@/store/WorkflowHasChangesStore";
import { useWorkflowPermanentId } from "../../WorkflowPermanentIdContext";
import { useCreateWorkflowMutation } from "../../hooks/useCreateWorkflowMutation";
import { workflowEditorPath } from "../../studioNavigation";
import type { QuestionInteraction, WorkflowCopyReview } from "../emberTypes";
import { Heading } from "./AccountGroupReceiptCard";
import { AttentionMarker, AttentionTray } from "./AttentionTray";
import { TONE_CLASSES } from "./receiptTone";

// Its promise settles after the card is gone, unlike the callbacks passed to `mutate`.
export type CreateWorkflow = ReturnType<
  typeof useCreateWorkflowMutation
>["mutateAsync"];

export function WorkflowCopyReviewCard({
  review,
  disabled,
  copying,
  lockReason,
  collapsed,
  onCollapsedChange,
  onCopy,
  onDecline,
  upNext,
}: {
  review: WorkflowCopyReview;
  disabled: boolean;
  copying: boolean;
  lockReason: string | null;
  collapsed: boolean;
  onCollapsedChange: (collapsed: boolean) => void;
  onCopy: (createWorkflow: CreateWorkflow) => void;
  onDecline: () => void;
  upNext?: string | null;
}) {
  const titleId = useId();
  const { mutateAsync } = useCreateWorkflowMutation();
  const editsThisWorkflow =
    useWorkflowPermanentId() === review.workflow_permanent_id;
  const hasUnsavedEdits = useWorkflowHasChangesStore(
    (state) => state.hasChanges,
  );
  return (
    <AttentionTray
      aria-label="Agent copy review"
      aria-describedby={titleId}
      title={`Make a copy of ${review.workflow_title}?`}
      titleId={titleId}
      wrapTitle
      collapsedTitle={`Ember is waiting on your answer about copying ${review.workflow_title}`}
      collapsed={collapsed}
      onCollapsedChange={onCollapsedChange}
      minimizeLabel="Minimize agent copy review"
      upNext={upNext}
    >
      <div className="flex min-h-0 flex-col gap-1.5 overflow-y-auto px-3 pb-2.5 pt-1 text-xs">
        <p className="[overflow-wrap:anywhere]">
          Version {review.version} ·{" "}
          <span className="font-mono text-[11px]">
            {review.workflow_permanent_id}
          </span>
        </p>
        <p className="text-muted-foreground">
          Creates a separate agent from this saved version and opens it with its
          own Ember chat. The original does not change.
        </p>
        {review.pending_proposal_excluded ||
        (editsThisWorkflow && hasUnsavedEdits) ? (
          <p className="text-amber-700 dark:text-yellow-400">
            This agent has changes that are not saved. The copy will not include
            them.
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
          disabled={disabled || copying}
          onClick={() => onCopy(mutateAsync)}
        >
          {copying ? "Making a copy…" : "Make a copy"}
        </Button>
        <Button
          size="sm"
          variant="ghost"
          className="h-7"
          disabled={disabled || copying}
          onClick={onDecline}
        >
          Don't copy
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

export function WorkflowCopyReceipt({
  interaction,
  review,
}: {
  interaction: QuestionInteraction;
  review: WorkflowCopyReview;
}) {
  const source = `${review.workflow_title} (version ${review.version})`;
  if (interaction.status === "pending") {
    return (
      <div data-interaction-id={interaction.interaction_id}>
        <AttentionMarker
          icon={
            <QuestionMarkCircledIcon
              aria-hidden
              className="size-3.5 shrink-0"
            />
          }
          title={
            review.claimed_at
              ? `Copying ${source}…`
              : `Ember asked to copy ${source}`
          }
        />
      </div>
    );
  }
  const approved = review.decision?.approved === true;
  const copyId = review.copy_workflow_permanent_id;
  const tone =
    interaction.status === "interrupted" || review.failure
      ? "error"
      : copyId
        ? "answered"
        : "neutral";
  const title = approved
    ? review.failure
      ? `${source} was not copied`
      : `You approved copying ${source}`
    : interaction.status === "resolved"
      ? `You declined. ${source} was not copied.`
      : `The copy review ended. ${source} was not copied.`;
  return (
    <div
      data-interaction-id={interaction.interaction_id}
      className={cn(
        "flex flex-col gap-1.5 rounded-lg border px-3 py-[11px] text-xs",
        TONE_CLASSES[tone].card,
      )}
    >
      <Heading tone={tone} title={title} />
      {copyId ? (
        <a
          className="pl-4 underline-offset-2 [overflow-wrap:anywhere] hover:underline"
          href={workflowEditorPath(copyId, true)}
          target="_blank"
          rel="noreferrer"
        >
          Open the copy: {copyId}
          <span className="sr-only"> (opens in new tab)</span>
        </a>
      ) : approved ? (
        <p className="max-h-24 overflow-y-auto pl-4 text-muted-foreground [overflow-wrap:anywhere]">
          {review.failure ??
            "The save did not report a result. Check your agents before asking for another copy."}
        </p>
      ) : null}
    </div>
  );
}
