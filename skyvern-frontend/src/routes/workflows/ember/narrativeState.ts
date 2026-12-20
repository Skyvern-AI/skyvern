// Pure reducer + types for the Ember turn-narrative bubble. Kept
// separate from NarrativeView.tsx so Vite Fast Refresh can hot-reload the
// component without re-evaluating reducer state, and so the reducer can be
// exercised under vitest without a JSX runtime.

import { formatElapsedSeconds } from "@/util/utils";
import { buildRevealOffsets } from "./actionReveal";
import {
  type ActivityBucket,
  BudgetExpiryOutcome,
  ConnectedAccountChoice,
  EmberResponseType,
  EmberSteerMessage,
  type CredentialSiteAnswer,
  type EmberTestInput,
  type EmberTestInputSource,
  DeliveredOutputFile,
  ProposalDisposition,
  RunOutcomeRole,
  SkippedPrefixBlock,
  EmberBlockProgressUpdate,
  EmberCodegenProgressUpdate,
  EmberDesignEndUpdate,
  EmberDesignStartUpdate,
  EmberNarrationUpdate,
  EmberRunOutcomeUpdate,
  EmberRunStartedUpdate,
  EmberScreenshotUpdate,
  EmberStreamErrorUpdate,
  EmberStreamResponseUpdate,
  EmberSteerDeliveredUpdate,
  EmberToolCallUpdate,
  CodeWriteDiff,
  EmberToolResultUpdate,
  EmberTurnStartUpdate,
  EmberWorkflowDraftUpdate,
  SkillUseEntry,
} from "./emberTypes";

export interface BudgetExpiryState {
  budgetExpired: true;
  source: "deadline" | "max_turns";
  reportProduced: boolean | null;
  stagedDraftId: string | null;
  drainFingerprint: string | null;
  // Test runs the turn's hard time limit left to their worker; the backend saves only their blocks as unfinished.
  leftRunIds: string[];
}

function parseBudgetExpiry(raw: unknown): BudgetExpiryState | null {
  if (!raw || typeof raw !== "object") return null;
  const value = raw as Record<string, unknown>;
  if (
    value.budgetExpired !== true ||
    (value.source !== "deadline" && value.source !== "max_turns")
  ) {
    return null;
  }
  return {
    budgetExpired: true,
    source: value.source,
    reportProduced:
      typeof value.reportProduced === "boolean" ? value.reportProduced : null,
    stagedDraftId:
      typeof value.stagedDraftId === "string" ? value.stagedDraftId : null,
    drainFingerprint:
      typeof value.drainFingerprint === "string"
        ? value.drainFingerprint
        : null,
    leftRunIds: Array.isArray(value.leftRunIds)
      ? value.leftRunIds.filter((id): id is string => typeof id === "string")
      : [],
  };
}

function budgetExpiryFromOutcome(
  outcome: BudgetExpiryOutcome | null | undefined,
): BudgetExpiryState | null {
  if (
    outcome?.budget_expired !== true ||
    (outcome.budget_expiry_source !== "deadline" &&
      outcome.budget_expiry_source !== "max_turns")
  ) {
    return null;
  }
  return {
    budgetExpired: true,
    source: outcome.budget_expiry_source,
    reportProduced: outcome.budget_expiry_report_produced ?? null,
    stagedDraftId: outcome.budget_expiry_staged_draft_id ?? null,
    drainFingerprint: outcome.drain_fingerprint ?? null,
    leftRunIds: [],
  };
}

// A block's recorded actions, fetched from the run timeline while the test run
// is live (polled from the first frame that carries the run id) and again at
// adjudication. block_progress carries no action detail, only the run id.
export interface RecordedActionSummary {
  actionId: string;
  label: string;
  summary: string | null;
  durationMs: number | null;
  failed: boolean;
  // The failing line of a code error; null for every other action, and when
  // the line is unknown.
  codeLine: number | null;
  // A failed action's full recorded failure text; the secure runner records none.
  response: string | null;
}

// One agent step call, read from the step's tool_calls in the same timeline
// response. Client-only like recorded actions: never saved with the turn.
export interface AgentStepCallSummary extends RecordedActionSummary {
  state: "running" | "completed" | "failed" | "skipped";
  childWorkflowRunBlockId: string | null;
}

// Client-synthesized event (never sent by the backend) that carries the
// fetched recorded actions into the reducer so the reveal schedule can be
// derived the same way as every other narrative update.
export interface EmberBlockActionsEvent {
  type: "client_block_actions";
  blocks: Array<{
    workflowRunBlockId: string;
    actions: RecordedActionSummary[];
    // Present only for an agent step; the latest applied response replaces the list.
    calls?: AgentStepCallSummary[];
  }>;
  receivedAtMs: number;
}

// Discriminated union of every event the reducer below consumes. The bubble
// derives all of its rendering from these payloads.
export type NarrativeEvent =
  | EmberTurnStartUpdate
  | EmberDesignStartUpdate
  | EmberDesignEndUpdate
  | EmberWorkflowDraftUpdate
  | EmberBlockProgressUpdate
  | EmberRunOutcomeUpdate
  | EmberRunStartedUpdate
  | EmberStreamResponseUpdate
  | EmberStreamErrorUpdate
  | EmberNarrationUpdate
  | EmberToolCallUpdate
  | EmberToolResultUpdate
  | EmberCodegenProgressUpdate
  | EmberSteerDeliveredUpdate
  | EmberScreenshotUpdate
  | EmberBlockActionsEvent;

// Block lifecycle states as observed via block_progress. The bubble groups
// failed-style states (failed, terminated, timed_out) under one chip and
// treats `skipped` and `stopped` as separate neutral states. `stopped` is a
// user cancel: it ran and was interrupted, which is not a failure and must
// never be rendered as one. `unfinished` is a block still running when a turn
// limit ended the turn; its run may still be going, so it is neither.
export type BlockUIState =
  | "queued"
  | "drafted"
  | "running"
  | "completed"
  | "failed"
  | "stopped"
  | "unfinished"
  | "skipped";

// Recorded per-run outcome verdict, distinct from lifecycle state: a row can
// be `completed` (it ran) yet carry a `not_demonstrated` verdict.
export type BlockOutcome =
  | "evaluating"
  | "demonstrated"
  | "not_demonstrated"
  | "not_evaluated";

export function isInterimOutcome(role: RunOutcomeRole | undefined): boolean {
  return role === "interim_build_test";
}

// The completion judge's verdict text is a backend log/policy contract, so it is rewritten
// at the display layer rather than at the source. The backend also appends it to the
// assistant's closing message, so both paths run through this. Unrecognized text passes through.
const JUDGE_REWRITES: ReadonlyArray<readonly [RegExp, string]> = [
  [
    /The run completed but did not demonstrate the goal outcome\(s\)\.\s*Missing evidence:\s*/g,
    "The run finished but didn't produce what you asked for: ",
  ],
  [
    /The run completed but did not demonstrate the goal outcome\(s\):\s*/g,
    "The run finished but didn't produce what you asked for: ",
  ],
  [
    /The run completed but did not demonstrate the goal outcome\(s\)\./g,
    "The run finished but didn't produce what you asked for.",
  ],
];

// Repair instruction aimed at the agent; the user is not the one editing blocks. The backend
// truncates display_reason to 160 chars, so it usually arrives cut at an arbitrary point.
const JUDGE_INSTRUCTION =
  "Add or fix the block that produces the missing outcome evidence, then re-run.";

// Only ever reached for text whose judge headline was recognized. The trailing-prefix scan
// would otherwise eat the last word of ordinary prose ("Choose option A" -> "Choose option").
function stripJudgeInstruction(text: string): string {
  const found = text.indexOf(JUDGE_INSTRUCTION);
  if (found !== -1) {
    return text.slice(0, found) + text.slice(found + JUDGE_INSTRUCTION.length);
  }
  // The 160-char budget cut the instruction short, so it always runs to end of string.
  for (let i = 1; i < text.length; i += 1) {
    if (!/\s/.test(text[i - 1]!)) continue;
    if (JUDGE_INSTRUCTION.startsWith(text.slice(i))) {
      return text.slice(0, i);
    }
  }
  return text;
}

export function humanizeJudgeText(text: string): string {
  const rewritten = JUDGE_REWRITES.reduce(
    (result, [pattern, replacement]) => result.replace(pattern, replacement),
    text,
  );
  // Free assistant prose never carries the judge headline, so leave it exactly as written.
  if (rewritten === text) {
    return text;
  }
  return stripJudgeInstruction(rewritten).replace(/ {2,}/g, " ").trim();
}

export function terminalNarrativeText(turn: TurnNarrativeState): string {
  if (turn.budgetExpiry?.reportProduced === false) {
    const limit =
      turn.budgetExpiry.source === "deadline" ? "time" : "model-call";
    const status = `This turn reached its ${limit} limit without producing a report.`;
    return turn.budgetExpiry.stagedDraftId
      ? `${status} A draft was staged during this session.`
      : status;
  }
  if (turn.budgetExpiry) {
    const drainReply = turn.terminalMessage?.trim() || "";
    if (drainReply) return drainReply;
  }
  return turn.narrativeSummary?.trim() || turn.terminalMessage?.trim() || "";
}

type BuildTestConnectFailureState =
  | "already_closed"
  | "provisioning_unavailable"
  | "cdp_connect_failed"
  | "browser_not_obtained"
  | "browser_capture_failed"
  | "occupied"
  | "billing_credit_admission_refusal"
  | "browser_start_capacity";

export function isBuildTestConnectFailureState(
  value: unknown,
): value is BuildTestConnectFailureState {
  return (
    value === "already_closed" ||
    value === "provisioning_unavailable" ||
    value === "cdp_connect_failed" ||
    value === "browser_not_obtained" ||
    value === "browser_capture_failed" ||
    value === "occupied" ||
    value === "billing_credit_admission_refusal" ||
    value === "browser_start_capacity"
  );
}

export type ReviewChange = "added" | "changed" | "unchanged" | "removed";
export type InputChange = "added" | "changed" | "removed";
export type BlockCoverage =
  | "current_source"
  | "different_source"
  | "never_run"
  | "unknown";

const BLOCK_COVERAGE: readonly BlockCoverage[] = [
  "current_source",
  "different_source",
  "never_run",
  "unknown",
];

// The canonical per-turn facts the backend publishes; card, pill and prose each
// render a projection of this bundle rather than deriving their own verdict.
export interface TurnFacts {
  factsAvailable: boolean;
  authoredBlockCount: number | null;
  matchingSourceBlockCount: number | null;
  evaluationState: BlockOutcome | null;
  runId: string | null;
  runCompleted: boolean | null;
  terminalCause: string | null;
  blocksRunThisTurn: number | null;
  // The failed run's own recorded reason, scrubbed at source. Survives a reload
  // even when no block carries an outcome reason of its own. Optional: turns
  // persisted before it was published carry no such key.
  recordedFailure?: string | null;
  ranCleanOnCurrentSource: boolean;
}

// The backend decides the tested claim and publishes it here; no surface recomputes it.
export function ranCleanOnCurrentSource(facts: TurnFacts | null): boolean {
  return facts?.ranCleanOnCurrentSource === true;
}

export interface ReviewProjection {
  blocks: Array<{
    label: string;
    blockType: string;
    change: ReviewChange;
    neverTested?: boolean;
    coverage?: BlockCoverage;
  }>;
  duplicateWrites: Array<{
    blockType: string;
    blockLabels: string[];
  }>;
  inputs?: Array<{ key: string; change: InputChange }>;
  // Blocks whose saved notes Ember's YAML left out, so the saved notes were kept.
  keptNotes?: string[];
  // The same for descriptions.
  keptDescriptions?: string[];
}

export interface BlockState {
  workflowRunBlockId: string;
  workflowRunId?: string;
  // The run block that ran this one (an agent step, loop or code-block fallback).
  parentWorkflowRunBlockId?: string;
  label: string;
  blockType: string;
  state: BlockUIState;
  // Undefined when no verdict was recorded (older backend or unadjudicated run).
  outcome?: BlockOutcome;
  outcomeReason?: string;
  outcomeRole?: RunOutcomeRole;
  // On a failed block, the backend's code for a refusal of access (see ACCESS_REFUSED_FAILURE_CODES).
  failureCode?: string;
  // Requested blocks the run did not execute, shown before this, the run's first card.
  skippedBefore?: SkippedPrefixBlock[];
  lastSeenIteration: number;
  // Tool calls and results emitted while this block was running are
  // appended here so the expanded card shows what the agent did.
  activity: ActivityEntry[];
  // ISO timestamps captured the first time the block was seen running and
  // the first time it landed in a terminal state. Drives the per-block
  // ``done · 0:14``-style elapsed pill in the card.
  startedAt: string | null;
  endedAt: string | null;
  // Recorded actions for progressive reveal. Undefined until the first fetch
  // resolves; grows by actionId as live polls return more (idempotent merge).
  recordedActions?: RecordedActionSummary[];
  // Epoch ms this block's reveal schedule starts counting from — staggered
  // past preceding blocks' schedules so a multi-block run reveals in order.
  recordedActionsAt?: number;
  agentStepCalls?: AgentStepCallSummary[];
}

export function hasObservedBlockEvidence(block: BlockState): boolean {
  return (
    block.workflowRunBlockId.length > 0 ||
    block.activity.length > 0 ||
    (block.recordedActions?.length ?? 0) > 0 ||
    block.recordedActionsAt !== undefined ||
    block.startedAt !== null ||
    block.endedAt !== null ||
    block.outcome !== undefined
  );
}

export interface ActivityEntry {
  reason?: string;
  activityBucket?: ActivityBucket;
  kind: "tool_call" | "tool_result" | "narration";
  // Free-text label rendered as a one-line summary in the card body.
  text: string;
  // Iteration of the agent loop that emitted the event. Used to dedupe
  // re-sent payloads and to align tool_result with its tool_call.
  iteration: number;
  // Tool name when kind is tool_call/tool_result.
  toolName?: string;
  // Product-safe label for rendering tool activity to users.
  displayLabel?: string;
  // The narrator's intent for the step, used only to group browse retries.
  activeLabel?: string;
  // Result success when kind is tool_result.
  success?: boolean;
  // A failed tool_result's sanitized failure text. Live-only: saved turns
  // do not carry it.
  detail?: string;
  // Server-computed line delta per code block this write changed. Absent on
  // every other row and on payloads from a backend that predates it.
  codeDiffs?: CodeWriteDiff[];
  // A successful run_browser_code result's operations as display phrases,
  // in order. Absent on every other row.
  browserSteps?: string[];
  // The run a block-running result dispatched, and where each of its inputs
  // came from. Absent on every other row.
  workflowRunId?: string;
  testInputs?: EmberTestInput[];
  // Stable per-event id used as React key.
  id: string;
  // Consecutive same-tool retries folded into this row by
  // condenseActivityEntries. Unset outside that transform.
  attempts?: number;
  // First-attempt identity for the reader-visible retry row. The current
  // entry keeps its real event id for correlation.
  retryRootId?: string;
  // Exact failed attempts hidden by retry condensation, retained for the
  // expanded evidence view.
  priorFailures?: ActivityEntry[];
  // Server timestamp of the first call represented by this condensed entry.
  // A settled tool_result otherwise retains only its completion timestamp,
  // which makes real multi-second work render as 0:00.
  activityStartedAt?: string;
  // Server clock read for this event, persisted so a hydrated turn reports the
  // same elapsed as the live one. Undefined against a backend that does not stamp.
  timestamp?: string;
  // Epoch ms this entry arrived on the live stream. Absent on hydrate, which
  // is what makes a reloaded narration render complete instead of replaying.
  receivedAtMs?: number;
}

// Closed vocabulary of the backend TurnOutcome.response_kind enum. Unknown
// wire values parse to null so a newer backend cannot crash the renderer.
export type TurnResponseKind =
  | "answer"
  | "build"
  | "clarify"
  | "diagnose"
  | "refuse"
  | "recover";

interface CallPresentation {
  bucket: ActivityBucket;
  reason?: string;
  startedAt?: string;
}

export interface TurnNarrativeState {
  callPresentations?: Record<string, CallPresentation>;
  turnId: string | null;
  turnIndex: number | null;
  responseType: EmberResponseType | null;
  proposalDisposition: ProposalDisposition | null;
  // Typed terminal response kind for the turn (TurnOutcome.response_kind).
  // Null on legacy rows and frames from an older backend.
  responseKind: TurnResponseKind | null;
  designStarted: boolean;
  designEnded: boolean;
  draft: {
    blockCount: number;
    blockLabels: string[];
    summary: string | null;
  } | null;
  blocks: BlockState[];
  terminal: "response" | "error" | null;
  terminalMessage: string | null;
  narrativeSummary: string | null;
  cancelled: boolean;
  // Block count of the canonical workflow at turn entry. Drives the edit-
  // vs-build chip derivation; the snap-back source is captured client-side
  // at submit so unsaved local canvas edits survive.
  priorBlockCount: number | null;
  // ISO timestamps from turn_start and the terminal frame. Drive the convo
  // aggregate pill's elapsed display across all turns.
  startedAt: string | null;
  endedAt: string | null;
  // Activity events fired BEFORE any block started running this turn
  // (design phase + pre-execution tool calls), rendered inside the Design card.
  designActivity: ActivityEntry[];
  // Live-only drafting progress from codegen_progress, never persisted. Holds
  // only what the row renders: the frames' cumulative character count changes
  // on every frame and would re-render the chat for nothing.
  codegenProgress: {
    blockLabels: string[];
    generationId: string | null;
  } | null;
  // Snapshot of the most recent factual run outcome.
  lastRunOutcome: {
    verdict: BlockOutcome;
    role?: RunOutcomeRole;
    displayReason: string | null;
    workflowRunId?: string;
  } | null;
  // Terminal-mode credential ask, from the credentialPrompt narrative signal.
  // reason is kept as a raw string — the card tolerates unknown tokens.
  credentialPrompt: { reason: string } | null;
  // Resolved pause outcome, from the credentialPause narrative signal.
  // "declined" means the pause engaged but never sent a frame, so no card.
  credentialPause: {
    outcome:
      | "connected"
      | "skipped"
      | "timeout"
      | "declined"
      | "signed_in"
      | "not_admitted"
      | "user_message";
    credentialId: string | null;
    name?: string;
    siteAnswer?: CredentialSiteAnswer;
    siteA?: string;
    savedSites?: string[];
    siteB?: string;
    // The tool call whose row was newest when the card was raised. Absent on
    // turns recorded before it was stamped.
    anchorToolCallId?: string;
  } | null;
  // Every pick card's credentialPause, oldest first; the backend sends it only when more than one settled.
  credentialPauses: NonNullable<TurnNarrativeState["credentialPause"]>[];
  // Silently auto-bound credential, from the credentialAutoBound narrative signal — rendered as a
  // receipt with a Change affordance so a confident-but-wrong pick can be corrected after the fact.
  credentialAutoBound: { credentialId: string; name: string } | null;
  // The last plan a successful set_work_plan stored this turn, kept apart from the activity rows
  // because their cap can trim the call's row in a long turn.
  workPlan?: TurnWorkPlan | null;
  // Every successful skill load and save this turn, kept off the capped activity rows for the same reason.
  skillUse?: SkillUseEntry[];
  connectedAccountChoices: ConnectedAccountChoice[];
  outputFiles: DeliveredOutputFile[];
  connectionCards: ConnectionCard[];
  demonstrationOffer: boolean;
  createdTriggers: CreatedTrigger[];
  canonicalWorkflowUnavailable: CanonicalWorkflowUnavailable | null;
  review: ReviewProjection | null;
  turnFacts: TurnFacts | null;
  budgetExpiry: BudgetExpiryState | null;
  // Messages the user sent into this turn, in the order the model received them.
  steerMessages: EmberSteerMessage[];
  // Browser frames captured for the agent this turn, in capture order.
  screenshots: TurnScreenshot[];
  // Live-only: a started run's skipped prefix, keyed by run id until the run's first block arrives.
  pendingSkippedPrefix: Record<string, SkippedPrefixBlock[]>;
}

export interface TurnScreenshot {
  artifactId: string;
  capturedAt: string;
  // The call that staged the frame; null places it by time alone.
  toolCallId: string | null;
}

export interface ConnectionCard {
  integrationId: string;
  integrationName: string;
  provider: "google" | "microsoft";
  scopeProfile: string | null;
  requiredScopes: string[];
  reconnectConnectionId: string | null;
  credentialBackends?: ("native" | "nango")[];
  // The step runs only on a Connected Gmail account, so a Google sign-in account is neither offered nor connected.
  connectedGmailOnly?: boolean;
}

export function connectionCardKey(card: ConnectionCard): string {
  return `${card.integrationId}:${card.reconnectConnectionId ?? "new"}`;
}

export interface TriggerFilter {
  label: string;
  value: string;
}

export interface CreatedTrigger {
  eventTriggerId: string;
  sourceKind: string;
  // The trigger's settings in plain words, e.g. { label: "From contains", value: "billing@" }.
  filters: TriggerFilter[];
  // Its source starts runs by itself once on, so switching it on is the only step left.
  firesOnItsOwn: boolean;
  // The account its source reads through, if any; the card names it from the live account list.
  connectionId: string | null;
}

export interface CanonicalWorkflowUnavailable {
  workflowPermanentId: string;
}

export const EMPTY_NARRATIVE: TurnNarrativeState = Object.freeze({
  turnId: null,
  turnIndex: null,
  responseType: null,
  proposalDisposition: null,
  responseKind: null,
  designStarted: false,
  designEnded: false,
  draft: null,
  blocks: [],
  terminal: null,
  terminalMessage: null,
  narrativeSummary: null,
  cancelled: false,
  priorBlockCount: null,
  startedAt: null,
  endedAt: null,
  designActivity: [],
  callPresentations: {},
  codegenProgress: null,
  lastRunOutcome: null,
  credentialPrompt: null,
  credentialPause: null,
  credentialPauses: [],
  credentialAutoBound: null,
  connectedAccountChoices: [],
  outputFiles: [],
  connectionCards: [],
  demonstrationOffer: false,
  createdTriggers: [],
  canonicalWorkflowUnavailable: null,
  review: null,
  turnFacts: null,
  budgetExpiry: null,
  steerMessages: [],
  screenshots: [],
  pendingSkippedPrefix: {},
}) as TurnNarrativeState;

// Caps to keep long-running narrations from unbounded growth (and to keep
// the rendered card from becoming a wall of text).
const MAX_ACTIVITY_ENTRIES = 30;
const MAX_DESIGN_ACTIVITY_ENTRIES = 50;
// Mirrors MAX_NARRATIVE_BLOCK_ATTEMPTS in context.py: a loop body mints a fresh
// run-block id every iteration, so the block list is unbounded without this.
const MAX_BLOCK_ATTEMPTS = 200;

// A saved turn at an activity cap may have dropped its oldest entries, so what it lacks is unknown.
export function activityMayBeTrimmed(narrative: TurnNarrativeState): boolean {
  return (
    narrative.designActivity.length >= MAX_DESIGN_ACTIVITY_ENTRIES ||
    narrative.blocks.some(
      (block) => block.activity.length >= MAX_ACTIVITY_ENTRIES,
    )
  );
}

// Some BE paths emit naive ISO datetimes (no timezone offset), e.g. the
// chat-history endpoint serializing SQLAlchemy created_at columns. JS
// Date.parse interprets those as local time, producing a multi-hour
// drift versus timestamps that ARE timezone-aware (narrative_payload
// startedAt/endedAt). Normalize to UTC when the offset is absent.
export function parseUtcIsoMs(iso: string | null | undefined): number | null {
  if (!iso) return null;
  const hasTz = /Z$|[+-]\d{2}:?\d{2}$/.test(iso);
  const ms = Date.parse(hasTz ? iso : `${iso}+00:00`);
  return Number.isFinite(ms) ? ms : null;
}

export function parseResponseKind(value: unknown): TurnResponseKind | null {
  return value === "answer" ||
    value === "build" ||
    value === "clarify" ||
    value === "diagnose" ||
    value === "refuse" ||
    value === "recover"
    ? value
    : null;
}

export function parseCredentialPrompt(
  value: unknown,
): TurnNarrativeState["credentialPrompt"] {
  if (!value || typeof value !== "object") return null;
  const reason = (value as Record<string, unknown>).reason;
  return typeof reason === "string" && reason.length > 0 ? { reason } : null;
}

export function parseCredentialPause(
  value: unknown,
): TurnNarrativeState["credentialPause"] {
  if (!value || typeof value !== "object") return null;
  const o = value as Record<string, unknown>;
  const outcome = o.outcome;
  const anchorToolCallId =
    typeof o.anchorToolCallId === "string" && o.anchorToolCallId
      ? o.anchorToolCallId
      : undefined;
  if (
    outcome !== "connected" &&
    outcome !== "skipped" &&
    outcome !== "timeout" &&
    outcome !== "declined" &&
    outcome !== "signed_in" &&
    outcome !== "not_admitted" &&
    outcome !== "user_message"
  ) {
    return null;
  }
  const siteAnswer =
    o.siteAnswer === "add" || o.siteAnswer === "no" ? o.siteAnswer : undefined;
  return {
    outcome,
    credentialId: typeof o.credentialId === "string" ? o.credentialId : null,
    anchorToolCallId,
    ...(typeof o.name === "string" && o.name ? { name: o.name } : {}),
    ...(siteAnswer
      ? {
          siteAnswer,
          siteA: typeof o.siteA === "string" ? o.siteA : undefined,
          savedSites:
            Array.isArray(o.savedSites) &&
            o.savedSites.every(
              (site): site is string => typeof site === "string",
            )
              ? o.savedSites
              : undefined,
          siteB: typeof o.siteB === "string" ? o.siteB : undefined,
        }
      : {}),
  };
}

export function parseCredentialPauses(
  value: unknown,
): TurnNarrativeState["credentialPauses"] {
  if (!Array.isArray(value)) return [];
  return value
    .map(parseCredentialPause)
    .filter(
      (pause): pause is NonNullable<TurnNarrativeState["credentialPause"]> =>
        pause !== null,
    );
}

export interface TurnWorkPlan {
  toolCallId: string;
  items: string[];
}

function parseStringList(value: unknown): string[] | null {
  return Array.isArray(value) && value.every((item) => typeof item === "string")
    ? [...value]
    : null;
}

function parseSkillUse(value: unknown): SkillUseEntry[] {
  if (!Array.isArray(value)) return [];
  const entries: SkillUseEntry[] = [];
  for (const item of value) {
    if (!item || typeof item !== "object") continue;
    const o = item as Record<string, unknown>;
    if (typeof o.toolCallId !== "string") continue;
    if (o.kind === "load" && (o.name === null || typeof o.name === "string")) {
      entries.push({ kind: "load", toolCallId: o.toolCallId, name: o.name });
    } else if (
      o.kind === "save" &&
      (o.scope === "organization" || o.scope === "workflow") &&
      typeof o.name === "string" &&
      typeof o.version === "number"
    ) {
      entries.push({
        kind: "save",
        toolCallId: o.toolCallId,
        scope: o.scope,
        name: o.name,
        version: o.version,
        previousVersion:
          typeof o.previousVersion === "number" ? o.previousVersion : null,
        workflowPermanentId:
          typeof o.workflowPermanentId === "string"
            ? o.workflowPermanentId
            : null,
      });
    }
  }
  return entries;
}

function parseTurnWorkPlan(value: unknown): TurnWorkPlan | null {
  if (!value || typeof value !== "object") return null;
  const o = value as Record<string, unknown>;
  const items = parseStringList(o.items);
  return typeof o.toolCallId === "string" && o.toolCallId && items
    ? { toolCallId: o.toolCallId, items }
    : null;
}

const TEST_INPUT_SOURCES: ReadonlySet<string> = new Set<EmberTestInputSource>([
  "copilot",
  "page",
  "earlier_run",
  "default",
  "placeholder",
]);

export function parseTestInputs(value: unknown): EmberTestInput[] | undefined {
  if (!Array.isArray(value)) return undefined;
  const inputs: EmberTestInput[] = [];
  for (const item of value) {
    if (!item || typeof item !== "object") continue;
    const row = item as Record<string, unknown>;
    if (typeof row.key !== "string" || typeof row.source !== "string") {
      continue;
    }
    if (!TEST_INPUT_SOURCES.has(row.source)) continue;
    inputs.push({
      key: row.key,
      source: row.source as EmberTestInputSource,
      sourceRunId:
        typeof row.sourceRunId === "string" ? row.sourceRunId : undefined,
    });
  }
  return inputs.length > 0 ? inputs : undefined;
}

export function parseCodeDiffs(value: unknown): CodeWriteDiff[] | undefined {
  if (!Array.isArray(value)) return undefined;
  const diffs: CodeWriteDiff[] = [];
  for (const item of value) {
    if (!item || typeof item !== "object") continue;
    const row = item as Record<string, unknown>;
    if (
      typeof row.label !== "string" ||
      typeof row.added !== "number" ||
      typeof row.removed !== "number"
    ) {
      continue;
    }
    diffs.push({
      label: row.label,
      added: row.added,
      removed: row.removed,
      patch: typeof row.patch === "string" ? row.patch : undefined,
      patchDropped: row.patchDropped === true,
    });
  }
  return diffs.length > 0 ? diffs : undefined;
}

export function parseConnectedAccountChoices(
  value: unknown,
): ConnectedAccountChoice[] {
  if (!Array.isArray(value)) return [];
  const choices: ConnectedAccountChoice[] = [];
  for (const item of value) {
    if (!item || typeof item !== "object") continue;
    const row = item as Record<string, unknown>;
    if (
      typeof row.connection_id !== "string" ||
      typeof row.name !== "string" ||
      typeof row.state !== "string"
    ) {
      continue;
    }
    choices.push({
      connection_id: row.connection_id,
      name: row.name,
      state: row.state,
      email_address:
        typeof row.email_address === "string" ? row.email_address : null,
    });
  }
  return choices;
}

export function parseOutputFiles(value: unknown): DeliveredOutputFile[] {
  if (!Array.isArray(value)) return [];
  return value.flatMap((item) => {
    if (!item || typeof item !== "object") return [];
    const row = item as Record<string, unknown>;
    return typeof row.artifact_id === "string" &&
      typeof row.filename === "string"
      ? [{ artifact_id: row.artifact_id, filename: row.filename }]
      : [];
  });
}

export function parseCredentialAutoBound(
  value: unknown,
): TurnNarrativeState["credentialAutoBound"] {
  if (!value || typeof value !== "object") return null;
  const o = value as Record<string, unknown>;
  const credentialId = o.credentialId;
  const name = o.name;
  return typeof credentialId === "string" &&
    credentialId.length > 0 &&
    typeof name === "string" &&
    name.length > 0
    ? { credentialId, name }
    : null;
}

export function parseCanonicalWorkflowUnavailable(
  value: unknown,
): CanonicalWorkflowUnavailable | null {
  if (!value || typeof value !== "object") return null;
  const row = value as Record<string, unknown>;
  return typeof row.workflow_permanent_id === "string" &&
    row.workflow_permanent_id.length > 0 &&
    row.candidate_published !== true &&
    row.test_started === false
    ? { workflowPermanentId: row.workflow_permanent_id }
    : null;
}

export function parseConnectionCards(value: unknown): ConnectionCard[] {
  if (!Array.isArray(value)) return [];
  const cards: ConnectionCard[] = [];
  const seen = new Set<string>();
  for (const item of value) {
    if (!item || typeof item !== "object") continue;
    const row = item as Record<string, unknown>;
    if (
      typeof row.integrationId !== "string" ||
      typeof row.integrationName !== "string" ||
      (row.provider !== "google" && row.provider !== "microsoft") ||
      !Array.isArray(row.requiredScopes)
    ) {
      continue;
    }
    const card: ConnectionCard = {
      integrationId: row.integrationId,
      integrationName: row.integrationName,
      provider: row.provider,
      scopeProfile:
        typeof row.scopeProfile === "string" ? row.scopeProfile : null,
      requiredScopes: row.requiredScopes.filter(
        (scope): scope is string => typeof scope === "string",
      ),
      reconnectConnectionId:
        typeof row.reconnectConnectionId === "string" &&
        row.reconnectConnectionId.length > 0
          ? row.reconnectConnectionId
          : null,
      ...(Array.isArray(row.credentialBackends)
        ? {
            credentialBackends: row.credentialBackends.filter(
              (backend): backend is "native" | "nango" =>
                backend === "native" || backend === "nango",
            ),
          }
        : {}),
      ...(row.connectedGmailOnly === true ? { connectedGmailOnly: true } : {}),
    };
    const key = connectionCardKey(card);
    if (seen.has(key)) continue;
    seen.add(key);
    cards.push(card);
  }
  return cards;
}

// Tool calls that write the workflow definition. update_workflow only
// validates/saves the draft; update_and_run_blocks also runs it, so it's
// the one AUTHORING_TOOLS member that's also a RUN_TOOLS member.
export const AUTHORING_TOOLS = new Set([
  "update_workflow",
  "update_and_run_blocks",
  "edit_block_and_run",
]);
export const ACCOUNT_GROUP_SUBMIT_TOOL = "run_workflow_for_accounts";
export const SINGLE_RUN_TOOL = "run_saved_workflow";
export const INPUT_GROUP_TOOL = "run_workflow_for_inputs";

export const RUN_TOOLS = new Set([
  "update_and_run_blocks",
  "edit_block_and_run",
  "run_blocks_and_collect_debug",
  "test_workflow_from_blank_browser",
]);

// Tool names we never surface in the user-facing activity log. Internal
// observation/maintenance tools are not interesting context for the user.
const ACTIVITY_TOOL_DENYLIST = new Set([
  "get_run_results",
  "get_browser_screenshot",
]);

// Version-skew fallback for the server-authored display_label: mirror of the
// backend _TOOL_ACTIVITY_DISPLAY_LABELS in narration.py.
const ACTIVITY_TOOL_DISPLAY_LABELS: Record<string, string> = {
  update_workflow: "Updating workflow",
  update_and_run_blocks: "Testing workflow",
  edit_block_and_run: "Editing and testing block",
  run_blocks_and_collect_debug: "Testing workflow",
  evaluate: "Inspecting page",
  click: "Interacting with page",
  type_text: "Entering text",
  scroll: "Interacting with page",
  select_option: "Selecting option",
  press_key: "Interacting with page",
  drag: "Interacting with page",
  hover: "Interacting with page",
  navigate_browser: "Opening page",
  wait_for_either_state: "Waiting for the page",
  skyvern_frame_list: "Finding embedded pages",
  skyvern_frame_switch: "Opening embedded page",
  skyvern_frame_main: "Returning to main page",
  skyvern_tab_list: "Listing browser tabs",
  skyvern_tab_new: "Opening a new tab",
  skyvern_tab_switch: "Switching tabs",
  skyvern_tab_close: "Closing a tab",
  list_workflow_schedules: "Checking this workflow's schedules",
  get_workflow_schedule: "Reading a schedule",
  create_workflow_schedule: "Creating a schedule",
  update_workflow_schedule: "Updating a schedule",
  enable_workflow_schedule: "Resuming a schedule",
  disable_workflow_schedule: "Pausing a schedule",
  delete_workflow_schedule: "Deleting a schedule",
  cancel_workflow_schedule: "Canceling a schedule",
  list_browser_profiles: "Checking saved browser profiles",
  get_browser_profile: "Reading a browser profile",
  create_browser_profile: "Saving a browser profile",
  get_block_schema: "Checking workflow block options",
  inspect_current_workflow: "Inspecting workflow",
  discover_workflow_entrypoint: "Finding the entry page",
  inspect_page_for_composition: "Inspecting the page",
  list_credentials: "Checking saved credentials",
  get_organization_usage_quota: "Checking account usage",
  create_webhook_trigger: "Creating a webhook trigger",
  create_google_sheet: "Creating a Google Sheet",
  test_trigger_mapping: "Testing the trigger mapping",
  list_workflow_triggers: "Checking this workflow's triggers",
  extend_browser_session: "Extending the browser session",
  read_chat_history: "Reading earlier messages in this chat",
  load_skill: "Loading a skill",
  read_skill_resource: "Reading a skill file",
  save_org_skill: "Saving a skill",
  delete_org_skill: "Deleting a skill",
  run_browser_code: "Working in the browser",
  fill_credential_field: "Entering saved credentials",
  edit_block: "Editing block",
  add_block: "Adding block",
  delete_block: "Deleting block",
  request_credential: "Requesting a credential",
  ask_user: "Asking you",
  set_work_plan: "Updating its plan",
  synthesize_demonstrated_block: "Building a block from the recorded steps",
  [ACCOUNT_GROUP_SUBMIT_TOOL]: "Reviewing the accounts with you",
  [SINGLE_RUN_TOOL]: "Reviewing the run with you",
  [INPUT_GROUP_TOOL]: "Reviewing the runs with you",
  get_account_group_status: "Checking the group runs",
  get_run_group_results: "Reading the group results",
  cancel_account_group: "Reviewing a cancel with you",
  hold_account_group: "Holding the group runs",
  resume_account_group: "Reviewing a resume with you",
  check_back_on_run_group: "Scheduling a later look at the group runs",
  delete_saved_credentials: "Reviewing a credential deletion with you",
};

// What kind of work a call did, for the activity log's per-step rollup. Keyed
// on the tool name alone; anything unlisted is a browser tool, which is what
// the MCP overlay adds.
export type ToolCallKind =
  | "browser"
  | "credential"
  | "plan"
  | "guidance"
  | "write"
  | "run"
  | "other";

const WRITE_TOOLS = new Set([
  ...AUTHORING_TOOLS,
  "edit_block",
  "add_block",
  "delete_block",
  "synthesize_demonstrated_block",
]);

const TOOL_CALL_KINDS: Record<string, ToolCallKind> = {
  list_credentials: "credential",
  fill_credential_field: "credential",
  request_credential: "credential",
  set_work_plan: "plan",
  get_workflow_knowledge: "guidance",
  ask_user: "other",
  get_block_schema: "other",
  validate_block: "other",
  inspect_current_workflow: "other",
  list_integrations: "other",
  request_connection: "other",
  offer_demonstration: "other",
  read_google_sheet: "other",
  create_google_sheet: "other",
  read_attached_pdf: "other",
  read_chat_history: "other",
  load_skill: "other",
  read_skill_resource: "other",
  save_org_skill: "other",
  delete_org_skill: "other",
  get_organization_usage_quota: "other",
  create_webhook_trigger: "other",
  test_trigger_mapping: "other",
  list_workflow_triggers: "other",
  extend_browser_session: "other",
  search_web: "other",
  list_org_workflows: "other",
  get_org_workflow: "other",
  list_workflow_runs: "other",
  list_workflow_schedules: "other",
  get_workflow_schedule: "other",
  create_workflow_schedule: "other",
  update_workflow_schedule: "other",
  enable_workflow_schedule: "other",
  disable_workflow_schedule: "other",
  cancel_workflow_schedule: "other",
  delete_workflow_schedule: "other",
  [ACCOUNT_GROUP_SUBMIT_TOOL]: "run",
  [SINGLE_RUN_TOOL]: "run",
  [INPUT_GROUP_TOOL]: "run",
  get_account_group_status: "other",
  get_run_group_results: "other",
  cancel_account_group: "other",
  hold_account_group: "other",
  resume_account_group: "other",
  check_back_on_run_group: "other",
  delete_saved_credentials: "other",
};

export function toolCallKind(toolName: string): ToolCallKind {
  if (RUN_TOOLS.has(toolName)) return "run";
  if (WRITE_TOOLS.has(toolName)) return "write";
  return TOOL_CALL_KINDS[toolName] ?? "browser";
}

export function toolActivityDisplayLabel(toolName?: string | null): string {
  if (!toolName) return "Working";
  return ACTIVITY_TOOL_DISPLAY_LABELS[toolName] ?? "Working";
}

function actionReason(value: unknown): string | undefined {
  return typeof value === "string" && value.trim() ? value.trim() : undefined;
}

function parseActivityBucket(value: unknown): ActivityBucket | undefined {
  if (!value || typeof value !== "object") return undefined;
  const bucket = value as Record<string, unknown>;
  if (bucket.kind === "design") return { kind: "design" };
  if (
    bucket.kind === "block" &&
    typeof bucket.workflow_run_block_id === "string" &&
    bucket.workflow_run_block_id
  ) {
    return {
      kind: "block",
      workflow_run_block_id: bucket.workflow_run_block_id,
    };
  }
  return undefined;
}

function buildActivityFromToolCall(
  event: EmberToolCallUpdate,
): ActivityEntry | null {
  if (ACTIVITY_TOOL_DENYLIST.has(event.tool_name)) {
    return null;
  }
  const displayLabel =
    event.display_label ?? toolActivityDisplayLabel(event.tool_name);
  return {
    kind: "tool_call",
    text: `${displayLabel}…`,
    iteration: event.iteration,
    toolName: event.tool_name,
    displayLabel,
    reason: actionReason(event.reason),
    activityBucket: parseActivityBucket(event.activity_bucket),
    activityStartedAt: event.timestamp ?? undefined,
    id: `tc-${event.tool_call_id}`,
    timestamp: event.timestamp ?? undefined,
  };
}

// summarize_tool_result's pre-SKY-13203 credential summary: "Found N credential(s)".
const LEGACY_CREDENTIAL_COUNT_SUMMARY_RE = /^Found \d+ credential\(s\)$/;

function buildActivityFromToolResult(
  event: EmberToolResultUpdate,
): ActivityEntry | null {
  if (ACTIVITY_TOOL_DENYLIST.has(event.tool_name)) {
    return null;
  }
  const displayLabel =
    event.display_label ?? toolActivityDisplayLabel(event.tool_name);
  // Drop only the legacy enumeration count a pre-SKY-13203 backend still emits
  // for credential lookups; a blocker explanation also arrives as a successful
  // summary and must survive.
  const suppressSummary =
    event.tool_name === "list_credentials" &&
    LEGACY_CREDENTIAL_COUNT_SUMMARY_RE.test(event.summary ?? "");
  return {
    kind: "tool_result",
    text: suppressSummary ? displayLabel : event.summary || displayLabel,
    iteration: event.iteration,
    toolName: event.tool_name,
    displayLabel,
    success: event.success,
    detail: event.detail || undefined,
    codeDiffs: parseCodeDiffs(event.code_diffs),
    browserSteps: parseStringList(event.browser_steps) ?? undefined,
    workflowRunId: event.workflow_run_id || undefined,
    testInputs: parseTestInputs(event.test_inputs),
    reason: actionReason(event.reason),
    activityBucket: parseActivityBucket(event.activity_bucket),
    activityStartedAt: event.activity_started_at ?? undefined,
    id: `tr-${event.tool_call_id}`,
    timestamp: event.timestamp ?? undefined,
  };
}

function buildActivityFromNarration(
  event: EmberNarrationUpdate,
  receivedAtMs: number,
): ActivityEntry {
  return {
    kind: "narration",
    text: event.narration,
    iteration: event.iteration,
    activeLabel: event.active_label ?? undefined,
    id: `n-${event.iteration}-${event.timestamp}`,
    timestamp: event.timestamp,
    receivedAtMs,
  };
}

// Shared "tc-<tool_call_id>" / "tr-<tool_call_id>" id-parsing convention.
export function toolCallIdOf(entry: ActivityEntry): string | undefined {
  return entry.kind === "tool_call" || entry.kind === "tool_result"
    ? entry.id.slice(3)
    : undefined;
}

// A tool_call still has no matching tool_result — the narrator can emit a
// TOOL_STARTED progress narration mid-flight (streaming_adapter.py), so
// checking only the LAST entry's kind isn't enough; match ids instead.
export function hasPendingToolCall(designActivity: ActivityEntry[]): boolean {
  const pending = new Set<string>();
  for (const entry of designActivity) {
    if (entry.kind === "tool_call") {
      pending.add(toolCallIdOf(entry) ?? "");
    } else if (entry.kind === "tool_result") {
      pending.delete(toolCallIdOf(entry) ?? "");
    }
  }
  return pending.size > 0;
}

// Folds each tool_call/tool_result pair into one row (pending while
// unresolved, replaced by its result once it lands) so a single tool
// invocation never renders as two chatter lines, then folds a run of
// same-tool retries into the last attempt's row with an attempt count —
// only the terminal outcome of a retry chain ever shows red, intermediate
// failed attempts stay quiet.
//
// Chronology, not just row count: a call is only replaced IN PLACE when
// nothing else streamed while it was pending. If a narration arrived first
// (the narrator can emit mid-flight progress on a slow call), replacing in
// place would render the result ahead of a narration that genuinely came
// earlier — so the stale pending row is dropped instead and the result
// lands at its own later, true position.
//
// The retry fold below deliberately ignores narration rows entirely for
// adjacency (tracks the last TOOL row, not literal array adjacency).
// Array position alone can't reliably tell "narration mid-flight during
// this attempt" from "narration genuinely between two attempts" once a
// retry's own narration is involved — a mid-flight narration during
// attempt 2 lands in the exact same ordered position as one that arrived
// between attempt 1 and attempt 2. Since there's no per-entry signal to
// disambiguate the two, narration never breaks a retry fold, full stop.
// Folding itself follows the same drop-and-reinsert rule as pairing above:
// the earlier attempt's row is removed rather than overwritten in place,
// so a narration that streamed before the later attempt's result still
// reads as arriving before it, not after.
//
// Correlation uses toolName plus displayLabel, which narrows the old
// toolName-only rule: edits of two differently-named blocks no longer fold.
// It is not full target identity — the label is humanized and length-capped,
// so `login_v1`/`login_v2` and two labels sharing a 40-char prefix still
// collide and fold. Raw-argument identity on the wire would close that.
//
// A tool without a dedicated backend summary falls back to a bare "OK"
// (summarize_tool_result in output_utils.py). That used to sit right below
// its own "<tool name> · calling…" row, so the tool name was still visible
// above it; condensing removes that row, leaving an unlabeled "OK" with no
// context. Substitute the humanized tool name only for that exact literal
// — a real backend summary always passes through untouched.
const UNMAPPED_TOOL_RESULT_FALLBACK = "OK";

function withHumanizedFallback(entry: ActivityEntry): ActivityEntry {
  if (
    entry.kind !== "tool_result" ||
    entry.text !== UNMAPPED_TOOL_RESULT_FALLBACK
  ) {
    return entry;
  }
  return {
    ...entry,
    text: entry.displayLabel ?? toolActivityDisplayLabel(entry.toolName),
  };
}

export function condenseActivityEntries(
  entries: ActivityEntry[],
): ActivityEntry[] {
  const callIndexById = new Map<string, number>();
  const paired: (ActivityEntry | null)[] = [];
  for (const entry of entries) {
    if (entry.kind === "tool_call") {
      const id = toolCallIdOf(entry);
      const idx = paired.push(entry) - 1;
      if (id !== undefined) callIndexById.set(id, idx);
      continue;
    }
    if (entry.kind === "tool_result") {
      const id = toolCallIdOf(entry);
      const idx = id !== undefined ? callIndexById.get(id) : undefined;
      if (idx !== undefined) {
        callIndexById.delete(id!);
        const call = paired[idx];
        const settled = {
          ...entry,
          reason: call ? call.reason : entry.reason,
          activityBucket: call?.activityBucket ?? entry.activityBucket,
          activityStartedAt:
            call?.activityStartedAt ??
            call?.timestamp ??
            entry.activityStartedAt,
        };
        paired[idx] = settled;
      } else {
        // Its tool_call was evicted past the activity cap — keep the
        // result visible rather than silently dropping it.
        paired.push(entry);
      }
      continue;
    }
    paired.push(entry);
  }
  const ordered = paired.filter((e): e is ActivityEntry => e !== null);
  ordered.sort((a, b) => {
    const first = parseUtcIsoMs(a.activityStartedAt ?? a.timestamp);
    const second = parseUtcIsoMs(b.activityStartedAt ?? b.timestamp);
    return first !== null && second !== null ? first - second : 0;
  });

  const condensed: (ActivityEntry | null)[] = [];
  let lastToolIdx = -1;
  for (const entry of ordered) {
    const prevTool = lastToolIdx >= 0 ? condensed[lastToolIdx] : undefined;
    const previousEndedMs = parseUtcIsoMs(prevTool?.timestamp);
    const currentStartedMs = parseUtcIsoMs(
      entry.activityStartedAt ?? entry.timestamp,
    );
    const followsPreviousAttempt =
      previousEndedMs === null ||
      currentStartedMs === null ||
      currentStartedMs >= previousEndedMs;
    const announcedRetry = condensed
      .slice(lastToolIdx + 1)
      .some((between) => between?.kind === "narration");
    if (
      prevTool &&
      entry.reason === undefined &&
      prevTool.reason === undefined &&
      entry.toolName !== undefined &&
      prevTool.toolName === entry.toolName &&
      (prevTool.displayLabel === undefined ||
        entry.displayLabel === undefined ||
        prevTool.displayLabel === entry.displayLabel) &&
      prevTool.success === false &&
      followsPreviousAttempt &&
      !announcedRetry
    ) {
      const { priorFailures: earlierFailures, ...previousAttempt } = prevTool;
      condensed[lastToolIdx] = null;
      lastToolIdx =
        condensed.push({
          ...entry,
          retryRootId: prevTool.retryRootId ?? prevTool.id,
          priorFailures: [
            ...(earlierFailures ?? []),
            previousAttempt as ActivityEntry,
          ],
          attempts: (prevTool.attempts ?? 1) + 1,
          activityStartedAt:
            prevTool.activityStartedAt ??
            prevTool.timestamp ??
            entry.activityStartedAt,
        }) - 1;
      continue;
    }
    const idx = condensed.push(entry) - 1;
    if (entry.toolName !== undefined) {
      lastToolIdx = idx;
    }
  }
  return condensed
    .filter((e): e is ActivityEntry => e !== null)
    .map(withHumanizedFallback);
}

function appendCapped<T>(arr: T[], entry: T, cap: number): T[] {
  const next = [...arr, entry];
  return next.length > cap ? next.slice(next.length - cap) : next;
}

function appendActivity(
  blocks: BlockState[],
  designActivity: ActivityEntry[],
  entry: ActivityEntry,
): { blocks: BlockState[]; designActivity: ActivityEntry[] } {
  const bucket = entry.activityBucket;
  const index =
    bucket?.kind === "block"
      ? blocks.findIndex(
          (block) => block.workflowRunBlockId === bucket.workflow_run_block_id,
        )
      : -1;
  if (index === -1) {
    return {
      blocks,
      designActivity: designActivity.some((saved) => saved.id === entry.id)
        ? designActivity
        : appendCapped(designActivity, entry, MAX_DESIGN_ACTIVITY_ENTRIES),
    };
  }
  const next = blocks.slice();
  const block = next[index]!;
  next[index] = {
    ...block,
    activity: block.activity.some((saved) => saved.id === entry.id)
      ? block.activity
      : appendCapped(block.activity, entry, MAX_ACTIVITY_ENTRIES),
  };
  return { blocks: next, designActivity };
}

function appendToolActivity(prev: TurnNarrativeState, entry: ActivityEntry) {
  const callId = toolCallIdOf(entry)!;
  const known = prev.callPresentations?.[callId];
  const active = prev.blocks.find((block) => block.state === "running");
  const bucket =
    known?.bucket ??
    entry.activityBucket ??
    (entry.kind === "tool_call" && active?.workflowRunBlockId
      ? {
          kind: "block" as const,
          workflow_run_block_id: active.workflowRunBlockId,
        }
      : { kind: "design" as const });
  const presentation: CallPresentation = known ?? {
    bucket,
    reason: entry.reason,
    startedAt: entry.activityStartedAt ?? entry.timestamp,
  };
  const immutable = {
    ...entry,
    activityBucket: presentation.bucket,
    reason: presentation.reason,
    activityStartedAt: presentation.startedAt,
  };
  return {
    ...appendActivity(prev.blocks, prev.designActivity, immutable),
    callPresentations: { ...prev.callPresentations, [callId]: presentation },
  };
}

function indexCallPresentations(
  entries: ActivityEntry[],
  blocks: BlockState[],
): Record<string, CallPresentation> {
  const index: Record<string, CallPresentation> = {};
  const record = (entry: ActivityEntry, bucket: ActivityBucket) => {
    const id = toolCallIdOf(entry);
    if (id !== undefined && index[id] === undefined)
      index[id] = {
        bucket: entry.activityBucket ?? bucket,
        reason: entry.reason,
        startedAt: entry.activityStartedAt ?? entry.timestamp,
      };
  };
  entries.forEach((entry) => record(entry, { kind: "design" }));
  blocks.forEach((block) =>
    block.activity.forEach((entry) =>
      record(
        entry,
        block.workflowRunBlockId
          ? { kind: "block", workflow_run_block_id: block.workflowRunBlockId }
          : { kind: "design" },
      ),
    ),
  );
  return index;
}

function attachCodeDiffsToActivity(
  blocks: BlockState[],
  designActivity: ActivityEntry[],
  targetId: string,
  codeDiffs: CodeWriteDiff[],
): { blocks: BlockState[]; designActivity: ActivityEntry[] } {
  const designIndex = designActivity.findIndex(
    (entry) => entry.id === targetId,
  );
  if (designIndex !== -1) {
    const nextDesignActivity = designActivity.slice();
    nextDesignActivity[designIndex] = {
      ...nextDesignActivity[designIndex]!,
      codeDiffs,
    };
    return { blocks, designActivity: nextDesignActivity };
  }

  const blockIndex = blocks.findIndex((block) =>
    block.activity.some((entry) => entry.id === targetId),
  );
  if (blockIndex === -1) return { blocks, designActivity };

  const nextBlocks = blocks.slice();
  const block = nextBlocks[blockIndex]!;
  const activityIndex = block.activity.findIndex(
    (entry) => entry.id === targetId,
  );
  const activity = block.activity.slice();
  activity[activityIndex] = { ...activity[activityIndex]!, codeDiffs };
  nextBlocks[blockIndex] = { ...block, activity };
  return { blocks: nextBlocks, designActivity };
}

export function mapBlockStatus(raw: string): BlockUIState {
  switch (raw) {
    case "running":
      return "running";
    case "completed":
      return "completed";
    case "drafted":
      return "drafted";
    case "failed":
    case "terminated":
    case "timed_out":
      return "failed";
    case "canceled":
      return "stopped";
    case "skipped":
      return "skipped";
    case "queued":
    default:
      return "queued";
  }
}

// A completed row claims the success affordance only when no recorded verdict
// contradicts it; `evaluating` and `not_demonstrated` both withhold the check.
export function isBlockOk(
  block: Pick<BlockState, "state" | "outcome">,
): boolean {
  if (block.state !== "completed") return false;
  return (
    block.outcome === undefined ||
    block.outcome === "demonstrated" ||
    block.outcome === "not_evaluated"
  );
}

// Stricter than isBlockOk: a block passed only when its run demonstrated it.
export function blockPassed(
  block: Pick<BlockState, "state" | "outcome">,
): boolean {
  return block.state === "completed" && block.outcome === "demonstrated";
}

// Labels that occur exactly once in the given set — the only labels safe to key
// recorded actions on when the run-block id is missing (a block that never
// reported progress, or an older backend). Loop iterations reuse a label, so an
// ambiguous label falls back to today's drop rather than mis-attributing.
function uniqueLabelSet(labels: Array<string | undefined>): Set<string> {
  const counts = new Map<string, number>();
  for (const label of labels) {
    if (!label) continue;
    counts.set(label, (counts.get(label) ?? 0) + 1);
  }
  const unique = new Set<string>();
  for (const [label, n] of counts) if (n === 1) unique.add(label);
  return unique;
}

export function applyNarrativeEvent(
  prev: TurnNarrativeState,
  event: NarrativeEvent,
  nowMs: number = Date.now(),
): TurnNarrativeState {
  switch (event.type) {
    case "turn_start":
      return {
        ...EMPTY_NARRATIVE,
        turnId: event.turn_id,
        turnIndex: event.turn_index,
        priorBlockCount: event.prior_block_count ?? null,
        startedAt: event.timestamp ?? null,
      };

    case "design_start":
      return { ...prev, designStarted: true };

    case "design_end":
      return { ...prev, designEnded: true };

    case "workflow_draft": {
      // Bubble shows the summary fields; canvas mid-turn rendering of
      // ``event.workflow`` is wired in EmberChat.tsx. A draft is a
      // workflow snapshot, not evidence that any block was authored or run,
      // so it never creates, reorders, or removes narrative block attempts.
      // The write's patch arrives here rather than on the tool_result, because a write and its
      // test share one tool call and that result lands only after the run. Attach it to the
      // call's own entry so the row shows the code as soon as it is written.
      const draftDiffs = parseCodeDiffs(event.code_diffs);
      const diffTarget =
        event.tool_call_id == null ? null : `tc-${event.tool_call_id}`;
      const withDiffs =
        draftDiffs === undefined || diffTarget === null
          ? { blocks: prev.blocks, designActivity: prev.designActivity }
          : attachCodeDiffsToActivity(
              prev.blocks,
              prev.designActivity,
              diffTarget,
              draftDiffs,
            );

      return {
        ...prev,
        draft: {
          blockCount: event.block_count,
          blockLabels: event.block_labels,
          summary: event.summary,
        },
        blocks: withDiffs.blocks,
        designActivity: withDiffs.designActivity,
        codegenProgress: null,
      };
    }

    case "codegen_progress": {
      // `blocks_drafted` is cumulative only WITHIN one authoring call: the
      // producer keys its state by output_index and opens each call with an
      // empty frame. One generation can carry several authoring calls, so union
      // rather than replace — otherwise a second call's opening frame erases
      // the blocks the first one drafted. A restarted generation opens the same
      // way, so a changed generation_id is what drops the abandoned labels; an
      // older server sends none, and every frame then counts as one generation.
      const generationId = event.generation_id ?? null;
      const drafting = prev.codegenProgress;
      const sameGeneration =
        drafting !== null && drafting.generationId === generationId;
      const drafted = sameGeneration ? drafting.blockLabels : [];
      const merged = drafted.concat(
        event.blocks_drafted.filter((label) => !drafted.includes(label)),
      );
      // Frames stay throttled but still arrive every couple of seconds naming
      // nothing new, and their character count — which nothing renders — moves
      // on every one. Returning prev unchanged is what keeps a fast stream from
      // re-rendering the chat between labels. The first frame of a generation
      // still has to land: it is what opens the row, and it carries no labels.
      if (sameGeneration && merged.length === drafted.length) {
        return prev;
      }
      return {
        ...prev,
        codegenProgress: { blockLabels: merged, generationId },
      };
    }

    case "block_progress": {
      const incomingState = mapBlockStatus(event.status);
      // Key on workflow_run_block_id, not block_label, so loop iterations
      // (e.g. a for_loop body) render as distinct rows.
      const existing = prev.blocks.findIndex(
        (b) => b.workflowRunBlockId === event.workflow_run_block_id,
      );
      const eventTs = event.timestamp ?? null;
      const previousBlock = existing >= 0 ? prev.blocks[existing]! : null;
      const startedAt =
        previousBlock?.startedAt ??
        (incomingState === "running" ? eventTs : null);
      const isTerminal =
        incomingState === "completed" ||
        incomingState === "failed" ||
        incomingState === "stopped" ||
        incomingState === "skipped";
      // Clear endedAt on retry-back-to-running so the elapsed pill doesn't
      // show stale "DONE · 2:00" while the block is active again. On each
      // terminal event take the latest wall clock so a retry-then-succeed
      // sequence reflects the final completion time, not the first failure.
      const endedAt = isTerminal ? eventTs : null;
      const runId = event.workflow_run_id;
      const pendingSkipped =
        previousBlock === null && runId
          ? prev.pendingSkippedPrefix[runId]
          : undefined;
      const baseEntry: BlockState = {
        workflowRunBlockId: event.workflow_run_block_id,
        workflowRunId: runId || previousBlock?.workflowRunId,
        parentWorkflowRunBlockId:
          event.parent_workflow_run_block_id ||
          previousBlock?.parentWorkflowRunBlockId,
        label: event.block_label,
        blockType: event.block_type,
        state: incomingState,
        // A late or replayed block_progress must not wipe a recorded verdict
        // or an already-fetched action replay; lifecycle frames never carry
        // either, so always keep the prior values.
        outcome: previousBlock?.outcome,
        outcomeReason: previousBlock?.outcomeReason,
        outcomeRole: previousBlock?.outcomeRole,
        failureCode: event.failure_code ?? undefined,
        skippedBefore: previousBlock?.skippedBefore ?? pendingSkipped,
        recordedActions: previousBlock?.recordedActions,
        recordedActionsAt: previousBlock?.recordedActionsAt,
        agentStepCalls: previousBlock?.agentStepCalls,
        lastSeenIteration: event.iteration,
        activity: previousBlock?.activity ?? [],
        startedAt,
        endedAt,
      };
      if (existing >= 0) {
        const nextBlocks = prev.blocks.slice();
        nextBlocks[existing] = baseEntry;
        return { ...prev, blocks: nextBlocks };
      }
      return {
        ...prev,
        pendingSkippedPrefix: pendingSkipped
          ? Object.fromEntries(
              Object.entries(prev.pendingSkippedPrefix).filter(
                ([id]) => id !== runId,
              ),
            )
          : prev.pendingSkippedPrefix,
        blocks: [...prev.blocks, baseEntry].slice(-MAX_BLOCK_ATTEMPTS),
      };
    }

    case "run_started": {
      // A pending placeholder rather than null: null lets notConfirmedOutcome fall back to an
      // earlier run's not_demonstrated block row.
      const lastRunOutcome =
        prev.lastRunOutcome !== null &&
        prev.lastRunOutcome.workflowRunId !== event.workflow_run_id
          ? {
              verdict: "not_evaluated" as const,
              role: "interim_build_test" as const,
              displayReason: null,
              workflowRunId: event.workflow_run_id,
            }
          : prev.lastRunOutcome;
      if (!event.skipped_prefix?.length) {
        return lastRunOutcome === prev.lastRunOutcome
          ? prev
          : { ...prev, lastRunOutcome };
      }
      return {
        ...prev,
        lastRunOutcome,
        pendingSkippedPrefix: {
          ...prev.pendingSkippedPrefix,
          [event.workflow_run_id]: event.skipped_prefix,
        },
      };
    }

    case "run_outcome": {
      // Apply the recorded verdict by run-block id only — no label fallback, so
      // a prior run's rows in the same turn keep their own verdict.
      const ids = new Set(event.workflow_run_block_ids);
      const blocks = prev.blocks.map((b) =>
        ids.has(b.workflowRunBlockId)
          ? {
              ...b,
              outcome: event.verdict,
              outcomeReason: event.display_reason ?? undefined,
              outcomeRole: event.role ?? "recorded",
            }
          : b,
      );
      return {
        ...prev,
        blocks,
        // Last-write-wins: an "evaluating" hold overwrites a stale failed
        // verdict from a prior run cycle within the same turn.
        lastRunOutcome: {
          verdict: event.verdict,
          role: event.role ?? "recorded",
          displayReason: event.display_reason ?? null,
          workflowRunId: event.workflow_run_id,
        },
      };
    }

    case "client_block_actions": {
      // Idempotent grow-merge: live polling re-fetches the same run repeatedly
      // and returns a growing action set. First sighting seeds the reveal
      // anchor (recordedActionsAt), staggered past preceding blocks' schedules
      // so a multi-block run replays in execution order. Later fetches append
      // only actions we haven't seen (keyed by actionId) and keep the anchor
      // fixed, so already-revealed rows never restart or duplicate.
      // ponytail: an existing action's fields (duration/summary) are frozen at
      // first sighting; if code-block streaming (null-then-backfill) makes that
      // visibly wrong, re-merge matched actionIds instead of skipping them.
      let carry = 0;
      let changed = false;
      // Match by run-block id only. A terminal frame restores each block's real
      // id from the live blocks (see the `response` case), so a post-terminal
      // fetch still matches by id — and a different run's ids never collide with
      // this turn's, keeping late fetches from cross-contaminating prior turns.
      const blocks = prev.blocks.map((block) => {
        const match = event.blocks.find(
          (entry) => entry.workflowRunBlockId === block.workflowRunBlockId,
        );
        if (!match) return block;
        let b = block;
        if (
          match.calls !== undefined &&
          JSON.stringify(match.calls) !== JSON.stringify(b.agentStepCalls)
        ) {
          changed = true;
          b = { ...b, agentStepCalls: match.calls };
        }
        if (match.actions.length === 0) return b;
        const existing = b.recordedActions;
        if (existing === undefined) {
          changed = true;
          const recordedActionsAt = event.receivedAtMs + carry;
          const offsets = buildRevealOffsets(
            match.actions.map((a) => a.durationMs),
          );
          carry += offsets[offsets.length - 1] ?? 0;
          return { ...b, recordedActions: match.actions, recordedActionsAt };
        }
        const known = new Set(existing.map((a) => a.actionId));
        const additions = match.actions.filter((a) => !known.has(a.actionId));
        if (additions.length === 0) return b;
        changed = true;
        return { ...b, recordedActions: [...existing, ...additions] };
      });
      return changed ? { ...prev, blocks } : prev;
    }

    case "tool_call": {
      const entry = buildActivityFromToolCall(event);
      // The model has finished streaming arguments: the call the drafting
      // frames described is executing, and its own row reports it from here.
      if (!entry) {
        return {
          ...prev,
          codegenProgress: null,
        };
      }
      const { blocks, designActivity, callPresentations } = appendToolActivity(
        prev,
        entry,
      );
      return {
        ...prev,
        blocks,
        designActivity,
        callPresentations,
        codegenProgress: null,
      };
    }

    case "steer_delivered": {
      const known = new Set(prev.steerMessages.map((item) => item.steer_id));
      return {
        ...prev,
        steerMessages: [
          ...prev.steerMessages,
          ...event.steer_messages.filter((item) => !known.has(item.steer_id)),
        ],
        // A delivery can abort the model call those drafting frames described.
        codegenProgress: null,
      };
    }

    case "screenshot":
      return prev.screenshots.some(
        (shot) => shot.artifactId === event.artifact_id,
      )
        ? prev
        : {
            ...prev,
            screenshots: [
              ...prev.screenshots,
              {
                artifactId: event.artifact_id,
                capturedAt: event.captured_at,
                toolCallId: event.tool_call_id ?? null,
              },
            ],
          };

    case "tool_result": {
      const planItems = parseStringList(event.work_plan);
      const workPlan = planItems
        ? { toolCallId: event.tool_call_id, items: planItems }
        : prev.workPlan;
      // Checked like a saved entry; a replayed event must not record the same call twice.
      const [used] = parseSkillUse([event.skill_use]);
      const skillUse =
        used &&
        !prev.skillUse?.some((entry) => entry.toolCallId === used.toolCallId)
          ? [...(prev.skillUse ?? []), used]
          : prev.skillUse;
      const entry = buildActivityFromToolResult(event);
      if (!entry) return { ...prev, workPlan, skillUse };
      const { blocks, designActivity, callPresentations } = appendToolActivity(
        prev,
        entry,
      );
      return {
        ...prev,
        blocks,
        designActivity,
        callPresentations,
        workPlan,
        skillUse,
      };
    }

    case "narration": {
      const entry = buildActivityFromNarration(event, nowMs);
      const { blocks, designActivity } = appendActivity(
        prev.blocks,
        prev.designActivity,
        entry,
      );
      return {
        ...prev,
        blocks,
        designActivity,
      };
    }

    case "response": {
      const hydrated = hydrateNarrativeFromPayload(event.narrative_payload);
      if (hydrated) {
        // The BE narrative_payload carries no client-only recordedActions, and
        // omits workflowRunBlockId for a block that never reported progress.
        // Re-associating by label carries both across, but only for a label that
        // occurs once — loop iterations reuse one and can't be told apart.
        const liveById = new Map(
          prev.blocks
            .filter((b) => b.workflowRunBlockId !== "")
            .map((b) => [b.workflowRunBlockId, b] as const),
        );
        const uniqueLiveLabels = uniqueLabelSet(
          prev.blocks.map((b) => b.label),
        );
        const uniqueHydratedLabels = uniqueLabelSet(
          hydrated.blocks.map((b) => b.label),
        );
        const liveByLabel = new Map(
          prev.blocks
            .filter((b) => uniqueLiveLabels.has(b.label))
            .map((b) => [b.label, b] as const),
        );
        const blocks = hydrated.blocks.map((b) => {
          const live =
            (b.workflowRunBlockId !== ""
              ? liveById.get(b.workflowRunBlockId)
              : undefined) ??
            (b.workflowRunBlockId === "" && uniqueHydratedLabels.has(b.label)
              ? liveByLabel.get(b.label)
              : undefined);
          if (!live) return b;
          return {
            ...b,
            workflowRunBlockId: live.workflowRunBlockId,
            parentWorkflowRunBlockId:
              b.parentWorkflowRunBlockId ?? live.parentWorkflowRunBlockId,
            recordedActions: live.recordedActions,
            recordedActionsAt: live.recordedActionsAt,
            agentStepCalls: live.agentStepCalls,
          };
        });
        return {
          ...hydrated,
          blocks,
          steerMessages:
            hydrated.steerMessages.length > 0
              ? hydrated.steerMessages
              : prev.steerMessages,
          responseType: event.response_type ?? hydrated.responseType,
          cancelled: event.cancelled ?? hydrated.cancelled,
          proposalDisposition:
            event.proposal_disposition ?? hydrated.proposalDisposition,
          terminalMessage: hydrated.terminalMessage ?? event.message,
          narrativeSummary:
            hydrated.narrativeSummary ??
            event.narrative_summary ??
            event.message,
          endedAt: hydrated.endedAt ?? event.response_time ?? prev.endedAt,
        };
      }

      // Close the design phase on terminal even when DESIGN_END never
      // arrived (a refusal turn can emit DESIGN_START via first
      // tool_called and then exit without persisting a workflow).
      // Some block_progress emissions only fire `running` without a
      // terminal status; resolve any still-running block to `completed`
      // so the chat doesn't show a stuck spinner after the turn is done.
      const terminalTs = event.response_time ?? null;
      const blocks = prev.blocks.map((b) =>
        b.state === "running"
          ? { ...b, state: "completed" as BlockUIState, endedAt: terminalTs }
          : b,
      );
      return {
        ...prev,
        responseType: event.response_type ?? prev.responseType,
        cancelled: event.cancelled ?? prev.cancelled,
        proposalDisposition:
          event.proposal_disposition ?? prev.proposalDisposition,
        designEnded: true,
        terminal: "response",
        terminalMessage: event.message,
        narrativeSummary: event.narrative_summary ?? event.message,
        endedAt: terminalTs ?? prev.endedAt,
        blocks,
      };
    }

    case "error": {
      // Same sweep as the response case: any block stuck in `running` at
      // terminal gets resolved so the chat doesn't show a stuck spinner.
      // On an error terminal we mark them `failed` rather than `completed`.
      const wallClock = prev.endedAt ?? new Date().toISOString();
      const blocks = prev.blocks.map((b) =>
        b.state === "running"
          ? { ...b, state: "failed" as BlockUIState, endedAt: wallClock }
          : b,
      );
      return {
        ...prev,
        designEnded: true,
        terminal: "error",
        terminalMessage: event.error,
        narrativeSummary: event.narrative_summary ?? null,
        endedAt: wallClock,
        blocks,
      };
    }

    default:
      // Exhaustiveness guard — any new NarrativeEvent variant added to the
      // union must extend this switch.
      return prev;
  }
}

function normalizeActivityEntries(raw: unknown): ActivityEntry[] {
  if (!Array.isArray(raw)) return [];
  const out: ActivityEntry[] = [];
  for (const item of raw) {
    if (!item || typeof item !== "object") continue;
    const o = item as Record<string, unknown>;
    const kind = o.kind;
    if (
      kind !== "tool_call" &&
      kind !== "tool_result" &&
      kind !== "narration"
    ) {
      continue;
    }
    if (typeof o.id !== "string" || typeof o.text !== "string") continue;
    out.push({
      kind,
      text: o.text,
      iteration: typeof o.iteration === "number" ? o.iteration : 0,
      toolName: typeof o.toolName === "string" ? o.toolName : undefined,
      displayLabel:
        typeof o.displayLabel === "string" ? o.displayLabel : undefined,
      activeLabel:
        typeof o.activeLabel === "string" ? o.activeLabel : undefined,
      success: typeof o.success === "boolean" ? o.success : undefined,
      codeDiffs: parseCodeDiffs(o.codeDiffs),
      browserSteps: parseStringList(o.browserSteps) ?? undefined,
      workflowRunId:
        typeof o.workflowRunId === "string" && o.workflowRunId
          ? o.workflowRunId
          : undefined,
      testInputs: parseTestInputs(o.testInputs),
      id: o.id,
      reason: actionReason(o.reason),
      activityBucket: parseActivityBucket(o.activityBucket),
      activityStartedAt:
        typeof o.activityStartedAt === "string"
          ? o.activityStartedAt
          : undefined,
      timestamp: typeof o.timestamp === "string" ? o.timestamp : undefined,
    });
  }
  return out;
}

function parseTurnFacts(raw: unknown): TurnFacts | null {
  if (!raw || typeof raw !== "object") return null;
  const value = raw as Record<string, unknown>;
  if (typeof value.factsAvailable !== "boolean") return null;
  const count = (key: string): number | null =>
    typeof value[key] === "number" ? (value[key] as number) : null;
  const text = (key: string): string | null =>
    typeof value[key] === "string" ? (value[key] as string) : null;
  const evaluationState = value.evaluationState;
  return {
    factsAvailable: value.factsAvailable,
    authoredBlockCount: count("authoredBlockCount"),
    matchingSourceBlockCount: count("matchingSourceBlockCount"),
    evaluationState:
      evaluationState === "demonstrated" ||
      evaluationState === "not_demonstrated" ||
      evaluationState === "not_evaluated"
        ? evaluationState
        : null,
    runId: text("runId"),
    runCompleted:
      typeof value.runCompleted === "boolean" ? value.runCompleted : null,
    terminalCause: text("terminalCause"),
    blocksRunThisTurn: count("blocksRunThisTurn"),
    recordedFailure: text("recordedFailure"),
    ranCleanOnCurrentSource: value.ranCleanOnCurrentSource === true,
  };
}

function parseReviewProjection(raw: unknown): ReviewProjection | null {
  if (!raw || typeof raw !== "object") return null;
  const value = raw as Record<string, unknown>;
  if (!Array.isArray(value.blocks) || !Array.isArray(value.duplicateWrites)) {
    return null;
  }
  const blocks: ReviewProjection["blocks"] = [];
  for (const rawBlock of value.blocks) {
    if (!rawBlock || typeof rawBlock !== "object") return null;
    const block = rawBlock as Record<string, unknown>;
    if (
      typeof block.label !== "string" ||
      typeof block.blockType !== "string" ||
      (block.change !== "added" &&
        block.change !== "changed" &&
        block.change !== "unchanged" &&
        block.change !== "removed") ||
      (block.neverTested !== undefined &&
        typeof block.neverTested !== "boolean")
    ) {
      return null;
    }
    // An unrecognised coverage value drops off this block rather than voiding the
    // whole projection, so a newer backend vocabulary cannot blank the review.
    blocks.push({
      label: block.label,
      blockType: block.blockType,
      change: block.change,
      neverTested: block.neverTested,
      coverage: BLOCK_COVERAGE.find((known) => known === block.coverage),
    });
  }
  const duplicateWrites: ReviewProjection["duplicateWrites"] = [];
  for (const rawGroup of value.duplicateWrites) {
    if (!rawGroup || typeof rawGroup !== "object") return null;
    const group = rawGroup as Record<string, unknown>;
    if (
      typeof group.blockType !== "string" ||
      !Array.isArray(group.blockLabels) ||
      !group.blockLabels.every((label) => typeof label === "string")
    ) {
      return null;
    }
    duplicateWrites.push({
      blockType: group.blockType,
      blockLabels: group.blockLabels,
    });
  }
  const labels = (raw: unknown): string[] =>
    Array.isArray(raw)
      ? raw.filter((label): label is string => typeof label === "string")
      : [];
  // Payloads persisted before inputs were published carry none, and a malformed row drops
  // alone rather than voiding the review.
  const inputs: NonNullable<ReviewProjection["inputs"]> = [];
  for (const rawInput of Array.isArray(value.inputs) ? value.inputs : []) {
    const input = (rawInput ?? {}) as Record<string, unknown>;
    if (
      typeof input.key === "string" &&
      (input.change === "added" ||
        input.change === "changed" ||
        input.change === "removed")
    ) {
      inputs.push({ key: input.key, change: input.change });
    }
  }
  return {
    blocks,
    duplicateWrites,
    inputs,
    keptNotes: labels(value.keptNotes),
    keptDescriptions: labels(value.keptDescriptions),
  };
}

function parseSkippedPrefix(raw: unknown): SkippedPrefixBlock[] | undefined {
  if (!Array.isArray(raw)) return undefined;
  const entries = raw.flatMap((item): SkippedPrefixBlock[] => {
    const obj = item as Record<string, unknown>;
    if (
      typeof obj?.label !== "string" ||
      (obj.kind !== "reused" && obj.kind !== "not_run")
    )
      return [];
    return [
      typeof obj.sourceWorkflowRunId === "string"
        ? {
            label: obj.label,
            kind: obj.kind,
            sourceWorkflowRunId: obj.sourceWorkflowRunId,
          }
        : { label: obj.label, kind: obj.kind },
    ];
  });
  return entries.length > 0 ? entries : undefined;
}

export function hydrateNarrativeFromPayload(
  payload: Record<string, unknown> | null | undefined,
): TurnNarrativeState | undefined {
  if (!payload || typeof payload !== "object") return undefined;
  const turnId = typeof payload.turnId === "string" ? payload.turnId : null;
  // turnIndex can be null on recovered route-error turns where the helper
  // building the payload had no chat-message scope; default to 0 so the
  // turn still hydrates and joins the convo-aggregate accounting.
  const turnIndex =
    typeof payload.turnIndex === "number" ? payload.turnIndex : 0;
  if (turnId === null) return undefined;

  const rawResponseType = payload.responseType;
  const responseType: EmberResponseType | null =
    rawResponseType === "REPLY" ||
    rawResponseType === "ASK_QUESTION" ||
    rawResponseType === "REPLACE_WORKFLOW"
      ? rawResponseType
      : null;
  const rawProposalDisposition = payload.proposalDisposition;
  const proposalDisposition: ProposalDisposition | null =
    rawProposalDisposition === "no_proposal" ||
    rawProposalDisposition === "auto_applicable" ||
    rawProposalDisposition === "review_untested" ||
    rawProposalDisposition === "review_tested"
      ? rawProposalDisposition
      : null;
  const draftRaw = payload.draft;
  const draft =
    draftRaw && typeof draftRaw === "object"
      ? {
          blockCount:
            typeof (draftRaw as Record<string, unknown>).blockCount === "number"
              ? ((draftRaw as Record<string, unknown>).blockCount as number)
              : 0,
          blockLabels: Array.isArray(
            (draftRaw as Record<string, unknown>).blockLabels,
          )
            ? ((draftRaw as Record<string, unknown>).blockLabels as string[])
            : [],
          summary:
            typeof (draftRaw as Record<string, unknown>).summary === "string"
              ? ((draftRaw as Record<string, unknown>).summary as string)
              : null,
        }
      : null;

  const blocksRaw = Array.isArray(payload.blocks) ? payload.blocks : [];
  const blocks: BlockState[] = blocksRaw
    .map((b) => {
      const obj = b as Record<string, unknown>;
      const outcome = ((): BlockOutcome | undefined => {
        const o = obj.outcome;
        if (
          o === "evaluating" ||
          o === "demonstrated" ||
          o === "not_demonstrated" ||
          o === "not_evaluated"
        )
          return o;
        return undefined;
      })();
      const outcomeRole: RunOutcomeRole | undefined =
        outcome === undefined
          ? undefined
          : obj.outcomeRole === "recorded" ||
              obj.outcomeRole === "adjudicated" ||
              obj.outcomeRole === "interim_build_test"
            ? obj.outcomeRole
            : "adjudicated";
      return {
        workflowRunBlockId:
          typeof obj.workflowRunBlockId === "string"
            ? obj.workflowRunBlockId
            : "",
        workflowRunId:
          typeof obj.workflowRunId === "string" && obj.workflowRunId
            ? obj.workflowRunId
            : undefined,
        parentWorkflowRunBlockId:
          typeof obj.parentWorkflowRunBlockId === "string" &&
          obj.parentWorkflowRunBlockId
            ? obj.parentWorkflowRunBlockId
            : undefined,
        label: typeof obj.label === "string" ? obj.label : "",
        blockType: typeof obj.blockType === "string" ? obj.blockType : "task",
        outcome,
        outcomeRole,
        outcomeReason:
          typeof obj.outcomeReason === "string" ? obj.outcomeReason : undefined,
        failureCode:
          typeof obj.failureCode === "string" ? obj.failureCode : undefined,
        skippedBefore: parseSkippedPrefix(obj.skippedBefore),
        state: ((): BlockState["state"] => {
          const s = obj.state;
          if (
            s === "queued" ||
            s === "drafted" ||
            s === "running" ||
            s === "completed" ||
            s === "failed" ||
            s === "stopped" ||
            s === "unfinished" ||
            s === "skipped"
          )
            return s;
          return "queued";
        })(),
        lastSeenIteration:
          typeof obj.lastSeenIteration === "number" ? obj.lastSeenIteration : 0,
        activity: normalizeActivityEntries(obj.activity),
        startedAt: typeof obj.startedAt === "string" ? obj.startedAt : null,
        endedAt: typeof obj.endedAt === "string" ? obj.endedAt : null,
      };
    })
    .filter(hasObservedBlockEvidence);

  const terminal = ((): TurnNarrativeState["terminal"] => {
    const t = payload.terminal;
    if (t === "response" || t === "error") return t;
    return null;
  })();

  // Hydrated payloads sometimes record a block as `running` when the BE
  // dropped its terminal `block_progress`. If the turn itself is terminal,
  // sweep any still-running block to a sensible final state so the UI
  // doesn't show a stuck spinner after the chat is loaded from history.
  const endedAtIso =
    typeof payload.endedAt === "string" ? (payload.endedAt as string) : null;
  const cancelled = payload.cancelled === true;
  const turnFacts = parseTurnFacts(payload.turnFacts);
  // The backend saves a left run's blocks as unfinished; any other block
  // cut off by a turn limit is a stop, never a failure.
  const budgetExpiry = parseBudgetExpiry(payload.budgetExpiry);
  const halted = budgetHalted({ turnFacts, budgetExpiry });
  const sweptBlocks: BlockState[] = terminal
    ? blocks.map((b) =>
        b.state === "running"
          ? {
              ...b,
              state:
                cancelled || halted
                  ? "stopped"
                  : terminal === "error"
                    ? "failed"
                    : "completed",
              endedAt: b.endedAt ?? endedAtIso,
            }
          : b,
      )
    : blocks;

  // The backend stamps a canceled block "failed" and a canceled turn's terminal
  // "error" (`_BLOCK_STATUS_TO_UI_STATE`, agent.py), so the settle frame and
  // every reload would repaint a user's own stop as a failure. `cancelled` is
  // the turn-level truth the same payload already carries.
  const stoppedBlocks: BlockState[] = cancelled
    ? sweptBlocks.map((b) =>
        b.state === "failed" ? { ...b, state: "stopped" as BlockUIState } : b,
      )
    : sweptBlocks;

  const priorBlockCount =
    typeof payload.priorBlockCount === "number"
      ? (payload.priorBlockCount as number)
      : null;

  return {
    ...EMPTY_NARRATIVE,
    turnId,
    turnIndex,
    responseType,
    cancelled,
    proposalDisposition,
    responseKind: parseResponseKind(payload.responseKind),
    designStarted: true,
    designEnded: true,
    draft,
    blocks: stoppedBlocks,
    designActivity: normalizeActivityEntries(payload.designActivity),
    callPresentations: indexCallPresentations(
      normalizeActivityEntries(payload.designActivity),
      stoppedBlocks,
    ),
    terminal,
    terminalMessage:
      typeof payload.terminalMessage === "string"
        ? (payload.terminalMessage as string)
        : null,
    narrativeSummary:
      typeof payload.narrativeSummary === "string"
        ? (payload.narrativeSummary as string)
        : null,
    priorBlockCount,
    startedAt:
      typeof payload.startedAt === "string"
        ? (payload.startedAt as string)
        : null,
    endedAt:
      typeof payload.endedAt === "string" ? (payload.endedAt as string) : null,
    credentialPrompt: parseCredentialPrompt(payload.credentialPrompt),
    credentialPause: parseCredentialPause(payload.credentialPause),
    credentialPauses: parseCredentialPauses(payload.credentialPauses),
    credentialAutoBound: parseCredentialAutoBound(payload.credentialAutoBound),
    workPlan: parseTurnWorkPlan(payload.workPlan),
    skillUse: parseSkillUse(payload.skillUse),
    connectedAccountChoices: parseConnectedAccountChoices(
      payload.connectedAccountChoices,
    ),
    outputFiles: parseOutputFiles(payload.outputFiles),
    connectionCards: parseConnectionCards(payload.connectionCards),
    demonstrationOffer: payload.demonstrationOffer === true,
    createdTriggers: parseCreatedTriggers(payload.createdTriggers),
    canonicalWorkflowUnavailable: parseCanonicalWorkflowUnavailable(
      payload.canonicalWorkflowUnavailable,
    ),
    review: parseReviewProjection(payload.review),
    turnFacts,
    budgetExpiry,
    steerMessages: parseSteerMessages(payload.steerMessages),
    screenshots: parseScreenshots(payload.screenshots),
  };
}

function parseCreatedTriggers(value: unknown): CreatedTrigger[] {
  if (!Array.isArray(value)) return [];
  return value.flatMap((item) =>
    typeof item === "object" &&
    item !== null &&
    typeof item.eventTriggerId === "string" &&
    typeof item.sourceKind === "string"
      ? [
          {
            eventTriggerId: item.eventTriggerId,
            sourceKind: item.sourceKind,
            filters: Array.isArray(item.filters)
              ? item.filters.filter(
                  (filter: unknown): filter is TriggerFilter =>
                    typeof filter === "object" &&
                    filter !== null &&
                    typeof (filter as TriggerFilter).label === "string" &&
                    typeof (filter as TriggerFilter).value === "string",
                )
              : [],
            firesOnItsOwn: item.firesOnItsOwn === true,
            connectionId:
              typeof item.connectionId === "string" ? item.connectionId : null,
          },
        ]
      : [],
  );
}

function parseScreenshots(value: unknown): TurnScreenshot[] {
  if (!Array.isArray(value)) return [];
  return value.flatMap((item) =>
    typeof item === "object" &&
    item !== null &&
    typeof item.artifactId === "string" &&
    typeof item.capturedAt === "string"
      ? [
          {
            artifactId: item.artifactId,
            capturedAt: item.capturedAt,
            toolCallId:
              typeof item.toolCallId === "string" ? item.toolCallId : null,
          },
        ]
      : [],
  );
}

function parseSteerMessages(value: unknown): EmberSteerMessage[] {
  if (!Array.isArray(value)) return [];
  return value.filter(
    (item): item is EmberSteerMessage =>
      typeof item === "object" &&
      item !== null &&
      typeof item.steer_id === "string" &&
      typeof item.text === "string" &&
      typeof item.delivered_at === "string",
  );
}

// History rows persisted before narrative_payload carried responseKind still
// have the adjacent persisted turn_outcome; graft its response_kind so
// clarify/refuse/recover history corrects retroactively. Build-kind rows use
// lifecycle and run facts, so grafting a response kind cannot change them.
export function hydrateHistoryNarrative(
  payload: Record<string, unknown> | null | undefined,
  turnOutcome:
    | (BudgetExpiryOutcome & {
        response_kind?: string | null;
        connected_account_choices?: ConnectedAccountChoice[] | null;
        output_files?: DeliveredOutputFile[] | null;
      })
    | null
    | undefined,
): TurnNarrativeState | undefined {
  const hydrated = hydrateNarrativeFromPayload(payload);
  if (!hydrated) return hydrated;
  const grafted = parseResponseKind(turnOutcome?.response_kind);
  const choices = parseConnectedAccountChoices(
    turnOutcome?.connected_account_choices,
  );
  const hasTurnOutcomeChoices =
    turnOutcome !== null &&
    turnOutcome !== undefined &&
    Object.prototype.hasOwnProperty.call(
      turnOutcome,
      "connected_account_choices",
    );
  return {
    ...hydrated,
    responseKind: hydrated.responseKind ?? grafted,
    connectedAccountChoices: hasTurnOutcomeChoices
      ? choices
      : hydrated.connectedAccountChoices,
    outputFiles: turnOutcome?.output_files
      ? parseOutputFiles(turnOutcome.output_files)
      : hydrated.outputFiles,
    budgetExpiry: hydrated.budgetExpiry ?? budgetExpiryFromOutcome(turnOutcome),
  };
}

export function formatElapsed(
  startedAt: string | null,
  endedAt: string | null,
): string | null {
  const startMs = parseUtcIsoMs(startedAt);
  const endMs = parseUtcIsoMs(endedAt);
  if (startMs === null || endMs === null) return null;
  return formatElapsedSeconds(endMs - startMs);
}

export function latestBlocksByLabel(blocks: BlockState[]): BlockState[] {
  const latest = new Map<string, BlockState>();
  for (const block of blocks) {
    latest.set(block.label, block);
  }
  return Array.from(latest.values());
}

export interface NotConfirmedOutcome {
  verdict: "not_demonstrated";
  displayReason: string | null;
  workflowRunId?: string;
}

function notDemonstratedBlock(blocks: BlockState[]): BlockState | null {
  for (let i = blocks.length - 1; i >= 0; i -= 1) {
    const block = blocks[i]!;
    if (
      block.outcome === "not_demonstrated" &&
      !isInterimOutcome(block.outcomeRole)
    ) {
      return block;
    }
  }
  return null;
}

export function notConfirmedOutcome(
  turn: Pick<TurnNarrativeState, "lastRunOutcome" | "turnFacts" | "blocks">,
): NotConfirmedOutcome | null {
  if (turn.lastRunOutcome !== null) {
    return turn.lastRunOutcome.verdict === "not_demonstrated" &&
      !isInterimOutcome(turn.lastRunOutcome.role)
      ? {
          verdict: "not_demonstrated",
          displayReason: turn.lastRunOutcome.displayReason,
          workflowRunId: turn.lastRunOutcome.workflowRunId,
        }
      : null;
  }
  // lastRunOutcome is live-only; a reloaded turn carries the same anchored verdict here.
  const evaluationState = turn.turnFacts?.evaluationState;
  if (evaluationState != null) {
    if (evaluationState !== "not_demonstrated") return null;
    return {
      verdict: "not_demonstrated",
      displayReason:
        turn.turnFacts?.recordedFailure ??
        notDemonstratedBlock(turn.blocks)?.outcomeReason ??
        null,
      workflowRunId: turn.turnFacts?.runId ?? undefined,
    };
  }
  const anchoredRunId = turn.turnFacts?.runId;
  const block = notDemonstratedBlock(
    anchoredRunId
      ? turn.blocks.filter(
          (b) => !b.workflowRunId || b.workflowRunId === anchoredRunId,
        )
      : turn.blocks,
  );
  return block === null
    ? null
    : {
        verdict: "not_demonstrated",
        displayReason: block.outcomeReason ?? null,
        workflowRunId: block.workflowRunId,
      };
}

// A deadline exit stamps terminal="error" for budget reasons; that is a halt,
// not a block failure, so no surface may give it failure's treatment.
export function isDeadlineHalt(turn: TurnNarrativeState): boolean {
  return (
    budgetHalted(turn) &&
    !latestBlocksByLabel(turn.blocks).some((b) => b.state === "failed")
  );
}

type TurnLimitFacts = Pick<TurnNarrativeState, "turnFacts" | "budgetExpiry">;

function budgetHalted(turn: TurnLimitFacts): boolean {
  return (
    turn.turnFacts?.terminalCause === "deadline_expired" ||
    turn.budgetExpiry !== null
  );
}
