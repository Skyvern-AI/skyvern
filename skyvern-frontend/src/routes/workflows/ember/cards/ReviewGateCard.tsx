import {
  ChevronDownIcon,
  Cross2Icon,
  DotsHorizontalIcon,
  MagicWandIcon,
} from "@radix-ui/react-icons";
import { useEffect, useLayoutEffect, useRef, useState } from "react";

import { Badge, type BadgeProps } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { WorkflowApiResponse } from "@/routes/workflows/types/workflowTypes";
import { CodeBlockWarningsNotice } from "@/routes/workflows/editor/nodes/CodeBlockNode/CodeBlockWarningsNotice";
import type { CodeBlockWarning } from "@/routes/workflows/editor/nodes/CodeBlockNode/useCodeBlockWarnings";
import { visitWorkflowBlocks } from "@/routes/workflows/workflowBlockUtils";

import { humanizeBlockLabel } from "../blockLabel";
import {
  everyTestBlockExecuted,
  failedLabelsByCode,
  failedOnlyOnRefusedAccess,
  hasFailedTestBlock,
} from "../emberPhases";
import {
  isBuildTestConnectFailureState,
  TurnNarrativeState,
  ranCleanOnCurrentSource,
} from "../narrativeState";
import type { EmberProposalMetadata } from "../emberTypes";
import {
  AppliedCheck,
  CardBody,
  CardFooter,
  CardHeader,
  CardPill,
  EmberCard,
  GutterRow,
  type PillTone,
} from "./cardChrome";
import { ACCEPT_BUTTON_CLASS, REJECT_BUTTON_CLASS } from "./cardLayout";
import {
  CHANGE_MARKERS,
  DuplicateWriteRows,
  InputChangeRows,
  ReviewCoverageBadge,
  humanizedList,
  reviewCoverageTag,
} from "./ReviewEvidence";
import { draftLanded, getDiffCardTitle } from "./diffCardTitle";

export type ReviewGateVerdict = "tested" | "untested" | null;
export type ReviewGateSettled = "accepted" | "rejected" | null;

// The backend stashes this marker on chat.proposed_workflow only for
// review_untested proposals; it's absent from the typed WorkflowApiResponse
// shape because it never round-trips through a real workflow save.
type LegacyProposedWorkflow = WorkflowApiResponse & {
  _copilot_unvalidated?: boolean;
};

// eslint-disable-next-line react-refresh/only-export-components
export function getReviewGateVerdict(
  turn: TurnNarrativeState | undefined,
  proposedWorkflow: WorkflowApiResponse | null,
): ReviewGateVerdict {
  if (turn && hasFailedTestBlock(turn)) {
    return "untested";
  }
  // A tested claim needs the turn's own facts behind it, so an absent bundle, partial
  // coverage or a halted turn reads as untested rather than falling through to green.
  const covered = ranCleanOnCurrentSource(turn?.turnFacts ?? null);
  if (
    covered &&
    (turn?.proposalDisposition === "review_tested" ||
      turn?.proposalDisposition === "auto_applicable")
  ) {
    return "tested";
  }
  if (turn?.proposalDisposition) {
    return "untested";
  }
  if (!proposedWorkflow) {
    return null;
  }
  const legacy = proposedWorkflow as LegacyProposedWorkflow;
  if (legacy._copilot_unvalidated) {
    return "untested";
  }
  // With no turn there are no facts to project from, so a still-pending gate stays
  // silent rather than inventing either verdict.
  if (!turn) {
    return null;
  }
  return covered ? "tested" : "untested";
}

// The stored candidate's disposition is the recorded verdict: the server re-records it when a
// later turn tests the same candidate bytes, so it outranks the turn that proposed them.
// eslint-disable-next-line react-refresh/only-export-components
export function getPendingReviewGateVerdict(
  turn: TurnNarrativeState | undefined,
  proposedWorkflow: WorkflowApiResponse | null,
  metadata: EmberProposalMetadata | null,
): ReviewGateVerdict {
  switch (metadata?.disposition) {
    case "review_tested":
    case "auto_applicable":
      return "tested";
    case "review_untested":
      return "untested";
    default:
      return getReviewGateVerdict(turn, proposedWorkflow);
  }
}

const END_TO_END_REAL_ACTIONS =
  "Testing end-to-end performs real actions on the site, so it can submit forms, " +
  "place orders, or send messages for real.";

// Read from the staged proposal, which every gate has, so the Test confirmation names the account on each of them.
// eslint-disable-next-line react-refresh/only-export-components
export function proposalUsesGmail(
  proposedWorkflow: WorkflowApiResponse | null,
): boolean {
  let found = false;
  visitWorkflowBlocks(
    proposedWorkflow?.workflow_definition?.blocks ?? [],
    (block) => {
      // The steps a Test click approves a personal Gmail account for; a saved Gmail app action runs as integration_action.
      found =
        block.block_type === "send_email" ||
        block.block_type === "email_inbox" ||
        (block.block_type === "integration_action" &&
          block.integration_id === "gmail");
      return found ? false : undefined;
    },
  );
  return found;
}

const PENDING_CHANGE_LIMIT = 4;

function stepNames(labels: string[]): string {
  return labels.map(humanizeBlockLabel).join(", ");
}

// Even with the compact tier, Reject beside the more menu needs ~215px; narrower rows move Reject
// into that menu. Both dropdowns render in a portal, so this cannot be a container query.
const FOLD_REJECT_BELOW_PX = 220;

// Cause-coded per the 2026-07-13 ruling on terminal states: red only for a write that
// failed, amber for one whose outcome we cannot read yet. Most Accept "failures" are a
// second click on a first click that had already saved, so amber is the honest colour.
const GATE_STATUS: Record<
  "accepting" | "accept" | "changed" | "recover" | "reload" | "saved",
  {
    label: string;
    variant: BadgeProps["variant"];
    line: string;
    // For the gates that outlive their proposal: the same cause, told to a user who has no
    // proposal left to act on, so it names an exit instead of pointing at the card.
    lineWithoutProposal?: string;
  }
> = {
  accepting: {
    label: "Accepting…",
    variant: "progress",
    line: "Saving your accepted changes.",
  },
  accept: {
    label: "Not saved",
    variant: "destructive",
    line: "Accept failed, so nothing was saved. The proposal is still pending.",
  },
  changed: {
    label: "Proposal changed",
    variant: "warning",
    line: "Nothing was saved because this proposal changed. Review it before accepting.",
    lineWithoutProposal:
      "This workflow changed, so your Accept didn't go through and the proposal is gone. Send Ember a new message to propose it again.",
  },
  recover: {
    label: "Confirming…",
    variant: "warning",
    line: "This may have saved. Don't save the workflow until Ember confirms.",
  },
  saved: {
    label: "Saved, not shown",
    variant: "warning",
    line: "Ember saved this change, but the editor couldn't load it. Try again — this replaces what's on the canvas — or reload the page, which discards unsaved canvas edits.",
  },
  reload: {
    label: "Couldn't reload",
    variant: "warning",
    line: "Couldn't reload this proposal, so it may be out of date. Try again, or reload the page — reloading discards unsaved canvas edits.",
  },
};

interface ReviewGateCardProps {
  turn?: TurnNarrativeState;
  // The staged proposal has a step that can use a personal Gmail account, which a Test click approves once.
  usesGmail?: boolean;
  // What the staged proposal's code blocks do that the person should know before accepting it.
  codeWarnings?: readonly CodeBlockWarning[];
  pending: boolean;
  verdict: ReviewGateVerdict;
  settled?: ReviewGateSettled;
  // Whether the footer renders at all, and whether Accept, Reject and Test may act; Review only
  // reads, so it stays live whenever the footer shows.
  actionsShown?: boolean;
  actionsEnabled: boolean;
  // Every action in the row acts on a staged proposal, so with none the row is locked: the gates
  // that outlive their proposal render for their message, not their buttons.
  hasProposal: boolean;
  // False only while this chat's Turn off is in flight: an Accept started then could write auto_accept
  // back on after it. Review and Reject write no auto_accept and stay available.
  acceptsEnabled?: boolean;
  onAccept: () => void;
  onAlwaysAccept: () => void;
  onReject: () => void;
  onReview: () => void;
  onTestEndToEnd?: () => void;
  accepting?: boolean;
  failure?: "accept" | "changed" | "recover" | "reload" | "saved" | null;
  onRetry?: () => void;
  gateId?: string;
  // Transient highlight when the pending-proposal chip scrolls to this gate.
  flash?: boolean;
  // Notes and descriptions exist only in the Doc view; off, the card matches a workflow without them.
  docEditorEnabled?: boolean;
  // The newest turn's terminal cause, null when that turn recorded none. A Test turn keeps the
  // proposal's owner, so a start it refused is recorded on a later turn than `turn`.
  latestTurnCause: string | null;
}

type ChangeRow = {
  key: string;
  label: string;
  marker: string;
  srLabel?: string;
  markerClass: string;
  struck: boolean;
  muted: boolean;
  coverageTag: string | null;
  neverTested: boolean;
};

const CHANGE_ORDER = (
  ["added", "changed", "removed", "unchanged"] as const
).map((change) => ({ change, ...CHANGE_MARKERS[change] }));

function changeRows(
  turn: TurnNarrativeState | undefined,
  tested: boolean,
): ChangeRow[] {
  const review = turn?.review ?? null;
  if (review) {
    return CHANGE_ORDER.flatMap((section) =>
      review.blocks
        .filter((block) => block.change === section.change)
        .map((block) => {
          const coverageTag = reviewCoverageTag(block, tested);
          return {
            key: `${block.change}-${block.label}`,
            label: block.label,
            marker: section.marker,
            srLabel: section.srLabel,
            markerClass: section.markerClass,
            struck: section.change === "removed",
            muted: section.change === "unchanged",
            coverageTag,
            neverTested: coverageTag === "Never tested",
          };
        }),
    );
  }
  return (turn?.draft?.blockLabels ?? []).map((label) => ({
    key: label,
    label,
    marker: "",
    markerClass: "text-muted-foreground",
    struck: false,
    muted: false,
    coverageTag: null,
    neverTested: false,
  }));
}

function blockCountLabel(
  rows: ChangeRow[],
  inputCount: number,
  docEditorEnabled: boolean,
): string | null {
  const noun = docEditorEnabled ? "step" : "block";
  const count = rows.filter((row) => !row.muted).length;
  const parts = [
    count > 0 ? `${count} ${count === 1 ? noun : `${noun}s`}` : null,
    inputCount > 0
      ? `${inputCount} ${inputCount === 1 ? "input" : "inputs"}`
      : null,
  ].filter((part) => part !== null);
  return parts.length > 0 ? parts.join(" · ") : null;
}

function ChangeList({
  turn,
  rows,
  limit,
  discarded,
  docEditorEnabled,
}: {
  turn: TurnNarrativeState | undefined;
  rows: ChangeRow[];
  limit?: number;
  discarded: boolean;
  docEditorEnabled: boolean;
}) {
  const [showAll, setShowAll] = useState(false);
  // A removal is never folded away, so a deletion cannot be accepted unseen.
  const capped = limit !== undefined && !showAll;
  const visible: ChangeRow[] = [];
  const hidden: ChangeRow[] = [];
  let shown = 0;
  for (const row of rows) {
    if (!capped || row.struck || shown < limit) {
      visible.push(row);
      if (!row.struck) shown += 1;
    } else {
      hidden.push(row);
    }
  }
  const hiddenNeverTested = hidden.filter((row) => row.neverTested).length;
  const inputs = turn?.review?.inputs ?? [];
  const duplicateWrites = turn?.review?.duplicateWrites ?? [];
  const kept = docEditorEnabled
    ? [
        { kind: "notes", labels: turn?.review?.keptNotes ?? [] },
        { kind: "descriptions", labels: turn?.review?.keptDescriptions ?? [] },
      ].filter((group) => group.labels.length > 0)
    : [];
  if (
    rows.length === 0 &&
    inputs.length === 0 &&
    duplicateWrites.length === 0 &&
    kept.length === 0
  )
    return null;
  return (
    <div>
      {visible.map((row) => (
        <GutterRow
          key={row.key}
          marker={row.marker}
          markerClass={row.markerClass}
          srLabel={row.srLabel}
        >
          <span
            title={row.label}
            className={
              discarded || row.struck
                ? "text-muted-foreground line-through"
                : row.muted
                  ? "text-muted-foreground"
                  : ""
            }
          >
            {humanizeBlockLabel(row.label)}
          </span>
          <ReviewCoverageBadge label={row.coverageTag} />
        </GutterRow>
      ))}
      <InputChangeRows inputs={inputs} discarded={discarded} />
      {hidden.length > 0 || showAll ? (
        <div className="pl-7 pt-0.5">
          <button
            type="button"
            aria-expanded={showAll}
            onClick={() => setShowAll((value) => !value)}
            className="text-[11px] text-sky-700 hover:underline dark:text-sky-300"
          >
            {showAll
              ? "Show less"
              : `Show ${hidden.length} more${hiddenNeverTested ? ` · ${hiddenNeverTested} never tested` : ""}`}
          </button>
        </div>
      ) : null}
      <DuplicateWriteRows groups={duplicateWrites} />
      {kept.map((group) => (
        <GutterRow
          key={group.kind}
          marker=""
          markerClass="text-muted-foreground"
        >
          <span
            className={
              discarded
                ? "text-muted-foreground line-through"
                : "text-muted-foreground"
            }
          >
            Kept your {group.kind} on {humanizedList(group.labels)}.
          </span>
        </GutterRow>
      ))}
    </div>
  );
}

// One pill so the header never truncates: the most severe note, plus how many more the expanded
// card lists.
function appliedNotesPill(
  turn: TurnNarrativeState | undefined,
  rows: ChangeRow[],
) {
  const notes: { text: string; tone: PillTone }[] = [];
  if (turn && hasFailedTestBlock(turn)) {
    notes.push(
      failedOnlyOnRefusedAccess(turn)
        ? { text: "Couldn't test", tone: "neutral" }
        : { text: "Test failed", tone: "amber" },
    );
  }
  const warnings = turn?.review?.duplicateWrites.length ?? 0;
  if (warnings > 0) {
    notes.push({
      text: `${warnings} ${warnings === 1 ? "warning" : "warnings"}`,
      tone: "amber",
    });
  }
  const neverTested = rows.filter((row) => row.neverTested).length;
  if (neverTested > 0) {
    notes.push({ text: `${neverTested} untested`, tone: "sky" });
  }
  const first = notes[0];
  if (!first) return null;
  return (
    <CardPill tone={first.tone}>
      {first.text}
      {notes.length > 1 ? (
        <>
          <span aria-hidden="true"> +{notes.length - 1}</span>
          <span className="sr-only">
            {` and ${notes.length - 1} more ${notes.length === 2 ? "note" : "notes"}`}
          </span>
        </>
      ) : null}
    </CardPill>
  );
}

function ResolvedReviewCard({
  turn,
  rows,
  rejected,
  accepted,
  title,
  gateId,
  flash,
  docEditorEnabled,
}: {
  turn: TurnNarrativeState | undefined;
  rows: ChangeRow[];
  rejected: boolean;
  accepted: boolean;
  title: string;
  gateId?: string;
  flash: boolean;
  docEditorEnabled: boolean;
}) {
  const [expanded, setExpanded] = useState(false);
  const applied =
    accepted || (turn !== undefined && draftLanded(turn, { rejected }));
  const inputCount = turn?.review?.inputs?.length ?? 0;
  const changedRows = rows.filter((row) => !row.muted);
  const names =
    changedRows.length > 0 && changedRows.length <= 2
      ? changedRows.map((row) => humanizeBlockLabel(row.label)).join(", ") +
        (inputCount > 0
          ? ` · ${inputCount} ${inputCount === 1 ? "input" : "inputs"}`
          : "")
      : blockCountLabel(rows, inputCount, docEditorEnabled);
  const hasDetail =
    rows.length > 0 ||
    inputCount > 0 ||
    (turn?.review?.duplicateWrites.length ?? 0) > 0;
  return (
    <EmberCard
      id={gateId}
      className={
        flash ? "ring-2 ring-sky-400/60 [transition:box-shadow_1.1s]" : ""
      }
    >
      <CardHeader
        icon={
          <>
            {rejected ? (
              <span
                aria-hidden="true"
                className="text-xs text-muted-foreground"
              >
                ↺
              </span>
            ) : applied ? (
              <AppliedCheck />
            ) : (
              <MagicWandIcon
                aria-hidden="true"
                className="h-3.5 w-3.5 text-muted-foreground"
              />
            )}
            {/* The glyph alone says nothing to a screen reader, and an auto-applied change
                shows the same glyph without a user decision behind it. */}
            {accepted || rejected ? (
              <span className="sr-only">
                {rejected
                  ? "Discarded, back to the previous version"
                  : "Accepted and saved to the workflow"}
              </span>
            ) : null}
          </>
        }
        title={
          rejected ? (
            <span className="text-muted-foreground">Discarded changes</span>
          ) : (
            title
          )
        }
        meta={names}
        wrapTitle
        right={
          rejected ? (
            <span className="text-[11px] text-muted-foreground">
              Back to the previous version
            </span>
          ) : (
            appliedNotesPill(turn, rows)
          )
        }
        expanded={expanded}
        onToggle={hasDetail ? () => setExpanded((value) => !value) : undefined}
      />
      {expanded ? (
        <CardBody>
          <ChangeList
            turn={turn}
            rows={rows}
            discarded={rejected}
            docEditorEnabled={docEditorEnabled}
          />
        </CardBody>
      ) : null}
    </EmberCard>
  );
}

export function ReviewGateCard({
  turn,
  usesGmail = false,
  codeWarnings = [],
  pending,
  verdict,
  settled = null,
  actionsEnabled,
  actionsShown = actionsEnabled,
  hasProposal,
  acceptsEnabled = true,
  onAccept,
  onAlwaysAccept,
  onReject,
  onReview,
  onTestEndToEnd,
  accepting = false,
  failure = null,
  onRetry,
  gateId,
  flash = false,
  docEditorEnabled = false,
  latestTurnCause,
}: ReviewGateCardProps) {
  const [confirmingTest, setConfirmingTest] = useState(false);
  const runTestRef = useRef<HTMLButtonElement>(null);
  const moreTriggerRef = useRef<HTMLButtonElement>(null);
  const bodyTestRef = useRef<HTMLButtonElement>(null);
  const retryRef = useRef<HTMLButtonElement>(null);
  // The confirmation replaces the row that opened it, so focus is placed by hand both ways.
  const restoreFocusRef = useRef(false);
  const selectingTestRef = useRef(false);
  const [actionsRow, setActionsRow] = useState<HTMLDivElement | null>(null);
  const [actionsRowNarrow, setActionsRowNarrow] = useState(false);
  // Measured once before paint so a card mounting in an already-narrow pane never shows Reject unfolded.
  useLayoutEffect(() => {
    if (!actionsRow || typeof ResizeObserver === "undefined") {
      return;
    }
    const measure = (width: number) =>
      setActionsRowNarrow(width > 0 && width < FOLD_REJECT_BELOW_PX);
    measure(actionsRow.getBoundingClientRect().width);
    const observer = new ResizeObserver(([entry]) => {
      measure(entry?.contentRect.width ?? 0);
    });
    observer.observe(actionsRow);
    return () => observer.disconnect();
  }, [actionsRow]);
  useEffect(() => {
    if (confirmingTest) {
      runTestRef.current?.focus();
    } else if (restoreFocusRef.current) {
      restoreFocusRef.current = false;
      // Only when focus went down with the confirmation; a lock may land while it is elsewhere.
      if (document.activeElement && document.activeElement !== document.body) {
        return;
      }
      // Under a lock the row that opened the confirmation is disabled, so Try again takes focus.
      [moreTriggerRef.current, bodyTestRef.current, retryRef.current]
        .find((el) => el && !el.matches(":disabled"))
        ?.focus();
    }
  }, [confirmingTest]);
  const closeConfirmation = () => {
    restoreFocusRef.current = true;
    setConfirmingTest(false);
  };
  // A tested candidate outranks what its proposing turn recorded about blocks and starts.
  const tested = verdict === "tested";
  const rows = changeRows(turn, tested);
  const rejected = settled === "rejected";
  const accepted = settled === "accepted";
  const title = turn
    ? getDiffCardTitle(turn, { pendingProposal: pending, rejected, accepted })
    : accepted
      ? "Applied changes"
      : "Proposed changes";

  if (!pending) {
    return (
      <ResolvedReviewCard
        turn={turn}
        rows={rows}
        rejected={rejected}
        accepted={accepted}
        title={title}
        gateId={gateId}
        flash={flash}
        docEditorEnabled={docEditorEnabled}
      />
    );
  }

  const gateStatus = failure
    ? GATE_STATUS[failure]
    : accepting
      ? GATE_STATUS.accepting
      : null;
  // A turn that records a cause never tests clean, so a cause on the newest turn postdates any tested
  // verdict and outranks it.
  const startFailureCause = latestTurnCause;
  const billingCreditRefusal =
    startFailureCause === "billing_credit_admission_refusal";
  const unsavedProfilePick =
    startFailureCause === "unsaved_browser_profile_pick";
  const testFailed = !tested && Boolean(turn && hasFailedTestBlock(turn));
  const testRefused =
    testFailed && turn !== undefined && failedOnlyOnRefusedAccess(turn);
  // Each cause is reported on its own: a refused account does not hide that a step needs a real email.
  const failedLabels =
    testFailed && turn !== undefined
      ? failedLabelsByCode(turn)
      : new Map<string, string[]>();
  const triggerEmailSteps = [
    ...(failedLabels.get("gmail_trigger_email_unavailable") ?? []),
    ...(failedLabels.get("outlook_trigger_email_unavailable") ?? []),
  ];
  const accountRefusedSteps =
    failedLabels.get("copilot_test_run_unsupported") ?? [];
  const needsTriggerEmail = triggerEmailSteps.length > 0;
  const showActions = actionsShown && hasProposal;
  const connectFailure = isBuildTestConnectFailureState(startFailureCause);
  // An editor test has no triggering email either, so it would fail that step the same way.
  const canTest =
    Boolean(onTestEndToEnd) &&
    !billingCreditRefusal &&
    !unsavedProfilePick &&
    !needsTriggerEmail;
  const testLabel = connectFailure
    ? "Retry in a fresh session"
    : "Test end-to-end";
  // The cases where running end-to-end is the next step rather than an option: every block ran on its own but
  // never together, the test could not start a browser at all, or Copilot's own test was refused an account
  // that the user's Test click can approve.
  const offerTestInBody =
    canTest &&
    (connectFailure ||
      testRefused ||
      (verdict === "untested" &&
        turn !== undefined &&
        everyTestBlockExecuted(turn) &&
        !testFailed));
  const actionsLocked = !actionsEnabled || accepting;
  // A lock that lands mid-confirmation would strand it behind the disabled fieldset.
  if (confirmingTest && actionsLocked) {
    restoreFocusRef.current = true;
    setConfirmingTest(false);
  }
  const showTestInBody = showActions && offerTestInBody && !confirmingTest;
  const hasBody =
    rows.length > 0 ||
    (turn?.review?.inputs?.length ?? 0) > 0 ||
    (turn?.review?.duplicateWrites.length ?? 0) > 0 ||
    showTestInBody ||
    needsTriggerEmail;

  const acceptSplit = acceptsEnabled ? (
    <div className="flex">
      <Button
        type="button"
        size="sm"
        onClick={onAccept}
        className={`${ACCEPT_BUTTON_CLASS} rounded-r-none [@container_gate-actions_(max-width:249px)]:px-2`}
      >
        Accept
      </Button>
      <DropdownMenu>
        {/* disabled on the trigger itself: Radix opens on pointerdown, which a disabled fieldset
            does not stop. */}
        <DropdownMenuTrigger asChild disabled={actionsLocked}>
          <Button
            type="button"
            size="sm"
            aria-label="More accept options"
            className={`${ACCEPT_BUTTON_CLASS} w-8 rounded-l-none border-l border-black/15 px-0 [@container_gate-actions_(max-width:249px)]:w-6`}
          >
            <ChevronDownIcon className="h-4 w-4" />
          </Button>
        </DropdownMenuTrigger>
        <DropdownMenuContent align="start" className="w-60">
          <DropdownMenuItem
            onSelect={onAlwaysAccept}
            className="flex-col items-start gap-0.5 text-xs"
          >
            Always accept
            <span className="text-[11px] leading-snug text-muted-foreground">
              Apply Ember&apos;s future changes in this chat without asking.
            </span>
          </DropdownMenuItem>
        </DropdownMenuContent>
      </DropdownMenu>
    </div>
  ) : null;

  const hasMoreMenu = canTest && !offerTestInBody;
  const foldRejectIntoMenu = hasMoreMenu && actionsRowNarrow;
  const moreMenu = hasMoreMenu ? (
    <DropdownMenu>
      <DropdownMenuTrigger asChild disabled={actionsLocked}>
        <Button
          ref={moreTriggerRef}
          type="button"
          size="sm"
          variant="outline"
          aria-label="More actions"
          className="w-8 px-0 [@container_gate-actions_(max-width:249px)]:w-7"
        >
          <DotsHorizontalIcon />
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent
        align="end"
        className="w-60"
        onCloseAutoFocus={(event) => {
          if (selectingTestRef.current) {
            selectingTestRef.current = false;
            event.preventDefault();
          }
        }}
      >
        {/* The menu renders outside the disabled fieldset, and a lock can land while it is open. */}
        <DropdownMenuItem
          disabled={actionsLocked}
          onSelect={() => {
            selectingTestRef.current = true;
            setConfirmingTest(true);
          }}
          className="flex-col items-start gap-0.5 text-xs"
        >
          {testLabel}
          <span className="text-[11px] leading-snug text-muted-foreground">
            Runs every block together on the real site.
          </span>
        </DropdownMenuItem>
        {foldRejectIntoMenu ? (
          <DropdownMenuItem
            disabled={actionsLocked}
            onSelect={onReject}
            className="text-xs text-red-700 focus:text-red-700 dark:text-red-400 dark:focus:text-red-400"
          >
            Reject
          </DropdownMenuItem>
        ) : null}
      </DropdownMenuContent>
    </DropdownMenu>
  ) : null;

  return (
    <EmberCard
      id={gateId}
      className={
        flash ? "ring-2 ring-sky-400/60 [transition:box-shadow_1.1s]" : ""
      }
    >
      <CardHeader
        icon={<MagicWandIcon className="h-3.5 w-3.5 text-muted-foreground" />}
        title={title}
        meta={blockCountLabel(
          rows,
          turn?.review?.inputs?.length ?? 0,
          docEditorEnabled,
        )}
        wrapTitle
        right={
          !verdict ? null : testRefused ? (
            <CardPill tone="neutral">Couldn&apos;t test</CardPill>
          ) : testFailed ? (
            <CardPill tone="amber">Test failed</CardPill>
          ) : verdict === "tested" ? (
            <CardPill tone="green">Tested</CardPill>
          ) : (
            <CardPill tone="sky">Untested</CardPill>
          )
        }
      />
      {hasBody ? (
        <CardBody>
          <ChangeList
            turn={turn}
            rows={rows}
            limit={PENDING_CHANGE_LIMIT}
            discarded={false}
            docEditorEnabled={docEditorEnabled}
          />
          {showTestInBody ? (
            <GutterRow marker="▷" markerClass="text-sky-600 dark:text-sky-400">
              <span className="text-muted-foreground">
                {connectFailure
                  ? null
                  : testRefused
                    ? "This test wasn't allowed to use your connected account. "
                    : "Each step was tested on its own, but not together yet. "}
                <button
                  ref={bodyTestRef}
                  type="button"
                  disabled={actionsLocked}
                  onClick={() => setConfirmingTest(true)}
                  className="font-medium text-sky-700 hover:underline disabled:opacity-60 dark:text-sky-300"
                >
                  {testLabel}
                </button>
                {testRefused ? " runs it once with your account." : null}
              </span>
            </GutterRow>
          ) : null}
          {needsTriggerEmail ? (
            <GutterRow marker="▷" markerClass="text-sky-600 dark:text-sky-400">
              <span className="text-muted-foreground">
                {triggerEmailSteps.length === 1
                  ? `${stepNames(triggerEmailSteps)} changes only the email that started the run, and a test from the editor has none. Send a matching email to test it.`
                  : `${stepNames(triggerEmailSteps)} change only the email that started the run, and a test from the editor has none. Send a matching email to test them.`}
                {accountRefusedSteps.length > 0
                  ? ` This test wasn't allowed to use your connected account, so it says nothing about ${stepNames(accountRefusedSteps)}.`
                  : null}
              </span>
            </GutterRow>
          ) : null}
        </CardBody>
      ) : null}
      {actionsShown ? (
        <CardFooter>
          {gateStatus ? (
            <div
              role={failure ? "alert" : "status"}
              className={`flex flex-wrap items-center gap-x-2 gap-y-1 ${hasProposal ? "mb-2" : ""}`}
            >
              <Badge
                variant={gateStatus.variant}
                className="shrink-0 px-1.5 py-0 text-[10px]"
              >
                {gateStatus.label}
              </Badge>
              <span className="min-w-0 flex-1 text-[11px] leading-snug text-muted-foreground">
                {(!hasProposal && gateStatus.lineWithoutProposal) ||
                  gateStatus.line}
              </span>
              {/* In recover and reload this is the only live control on the card, so it is a
                  button in its own right and sits outside the disabled action row. */}
              {onRetry ? (
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  disabled={accepting}
                  ref={retryRef}
                  onClick={onRetry}
                  className="shrink-0"
                >
                  Try again
                </Button>
              ) : null}
            </div>
          ) : null}
          {/* A second Accept while one is in flight loses the race server-side, and a
              proposal that could not be re-read may be stale, so the decisions stay locked.
              Review only opens the comparison, which carries the same lock, so it sits
              outside the disabled groups. */}
          {hasProposal ? (
            <div className="min-w-0">
              <CodeBlockWarningsNotice
                warnings={codeWarnings}
                label={humanizeBlockLabel}
                className="mb-2"
              />
              {billingCreditRefusal ? (
                <p className="pb-2 text-[11px] leading-snug text-muted-foreground">
                  No browser or run started because credits are exhausted.{" "}
                  <a
                    href="/billing"
                    className="font-medium text-sky-700 underline underline-offset-2 dark:text-sky-300"
                  >
                    Go to Billing
                  </a>
                  .
                </p>
              ) : null}
              {unsavedProfilePick ? (
                <p className="pb-2 text-[11px] leading-snug text-muted-foreground">
                  No run started: this proposal changes the browser profile.
                  Accept it to let the test load that profile.
                </p>
              ) : null}
              {confirmingTest && canTest ? (
                <>
                  <p className="pb-2 text-xs leading-snug text-foreground dark:text-slate-200">
                    {END_TO_END_REAL_ACTIONS}
                    {usesGmail
                      ? " If a step uses your personal Gmail account, this run can use it, once."
                      : null}
                  </p>
                  <div className="flex items-center gap-2">
                    <Button
                      ref={runTestRef}
                      type="button"
                      size="sm"
                      onClick={() => {
                        closeConfirmation();
                        onTestEndToEnd?.();
                      }}
                    >
                      Run test
                    </Button>
                    <Button
                      type="button"
                      size="sm"
                      variant="outline"
                      onClick={closeConfirmation}
                    >
                      Cancel
                    </Button>
                  </div>
                </>
              ) : (
                // Reject collapses to an icon below 300px and the controls tighten below 250px, so the
                // row fits on one line down to ~190px; with the more menu, Reject folds into it.
                <div
                  ref={setActionsRow}
                  className="[container-name:gate-actions] [container-type:inline-size]"
                >
                  <div className="flex flex-wrap items-center gap-2 [@container_gate-actions_(max-width:249px)]:gap-1.5">
                    {acceptSplit ? (
                      <fieldset
                        disabled={actionsLocked}
                        className="min-w-0 disabled:opacity-60"
                      >
                        {acceptSplit}
                      </fieldset>
                    ) : null}
                    <Button
                      type="button"
                      size="sm"
                      variant="outline"
                      onClick={onReview}
                      className="[@container_gate-actions_(max-width:249px)]:px-2"
                    >
                      Review
                    </Button>
                    <fieldset
                      disabled={actionsLocked}
                      className="ml-auto flex min-w-0 items-center gap-2 disabled:opacity-60 [@container_gate-actions_(max-width:249px)]:gap-1.5"
                    >
                      {foldRejectIntoMenu ? null : (
                        <Button
                          type="button"
                          size="sm"
                          variant="outline"
                          onClick={onReject}
                          aria-label="Reject"
                          title="Reject"
                          className={`${REJECT_BUTTON_CLASS} w-8 px-0 [@container_gate-actions_(max-width:249px)]:w-7 [@container_gate-actions_(min-width:300px)]:w-auto [@container_gate-actions_(min-width:300px)]:px-3`}
                        >
                          <Cross2Icon className="[@container_gate-actions_(min-width:300px)]:hidden" />
                          <span className="hidden [@container_gate-actions_(min-width:300px)]:inline">
                            Reject
                          </span>
                        </Button>
                      )}
                      {moreMenu}
                    </fieldset>
                  </div>
                </div>
              )}
            </div>
          ) : null}
        </CardFooter>
      ) : null}
    </EmberCard>
  );
}
