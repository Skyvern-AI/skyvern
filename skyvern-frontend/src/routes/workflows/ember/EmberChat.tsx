import type {
  EmberAcceptSnapshot,
  EditorStateSnapshot,
  RestoreResult,
} from "../editor/editorStateSnapshot";
import { ATTACHMENT_SIZE_LIMIT_BYTES } from "./attachmentLimits";
import { toBackendYaml } from "@/util/backendYaml";
import { bidiIsolate } from "@/util/bidiText";
import { flushBufferedEditorEdits } from "@/hooks/useDeferredLockedEdit";
import { hashKey } from "@tanstack/react-query";
import {
  type AcceptAttempt,
  applyWroteNothing,
  type GateFailure,
  gateFailureAllowsAction,
  proposalTokenOf,
  definitiveAcceptRejection,
} from "./acceptFence";
import {
  beginEmberAcceptance,
  EMBER_CHANGE_PENDING_MESSAGE,
  readStoredAccept,
  storePendingAccept,
  reconcileYamlDraftAfterGraphChange,
  finishEmberAcceptance,
  refuseMutationDuringYamlCommit,
  useWorkflowYamlEditorStore,
  withEmberAcceptance,
} from "@/store/WorkflowYamlEditorStore";
import { ArtifactDownloadLink } from "@/components/ArtifactDownloadLink";
import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { StartFromCards } from "@/components/StartFromCards";
import { useWorkflowDocEditorFlag } from "@/hooks/useWorkflowDocEditorFlag";
import {
  Fragment,
  useState,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useCallback,
  memo,
  type ReactNode,
} from "react";
import {
  isAxiosError,
  type AxiosInstance,
  type AxiosRequestConfig,
} from "axios";
import { getClient, deleteUploadedFileOnPageExit } from "@/api/AxiosClient";
import { queryClient } from "@/api/QueryClient";
import {
  adoptDebugSession,
  adoptHandedOffBrowser,
} from "@/routes/workflows/hooks/useDebugSessionQuery";
import { moveDebugBrowser } from "@/routes/workflows/studio/useSwitchDebugBrowser";
import {
  ActionsApiResponse,
  type DebugSessionApiResponse,
  ActionTypes,
  type CredentialApiResponse,
  getReadableActionType,
  Status,
} from "@/api/types";
import { useCredentialGetter } from "@/hooks/useCredentialGetter";
import { CredentialsModal } from "@/routes/credentials/CredentialsModal";
import { CredentialModalTypes } from "@/routes/credentials/useCredentialModalState";
import { Link, useLocation, useNavigate, useParams } from "react-router-dom";
import { useWorkflowPermanentId } from "@/routes/workflows/WorkflowPermanentIdContext";
import {
  ReloadIcon,
  Cross2Icon,
  ChevronDownIcon,
  ArrowUpIcon,
  FileIcon,
  PlusIcon,
  PauseIcon,
  ExclamationTriangleIcon,
  DownloadIcon,
} from "@radix-ui/react-icons";
import { createPortal, flushSync } from "react-dom";
import { useWorkflowHasChangesStore } from "@/store/WorkflowHasChangesStore";
import { useWorkflowTitleStore } from "@/store/WorkflowTitleStore";
import { useEmberActionStore } from "@/store/useEmberActionStore";
import { useManualSignInStore } from "@/store/useManualSignInStore";
import {
  noteDemonstrationStartFailed,
  useRecordingLauncherStore,
  type StartDemonstrationOptions,
} from "@/store/useRecordingLauncherStore";
import { useStudioBrowserStore } from "@/store/useStudioBrowserStore";
import {
  type EmberAttention,
  useEmberHeaderStore,
} from "@/store/useEmberHeaderStore";
import {
  buildEmberContext,
  buildWorkflowYamlDocument,
  restoreEmberSettings,
  withheldEmberSettingsDigest,
} from "@/routes/workflows/editor/workflowYamlDocument";
import { apiWorkflowToSettings } from "@/routes/workflows/editor/apiWorkflowToSettings";
import { convert } from "@/routes/workflows/editor/workflowEditorUtils";
import { useWorkflowSnapshotStore } from "@/store/WorkflowSnapshotStore";
import {
  WorkflowApiResponse,
  WorkflowSettings,
} from "@/routes/workflows/types/workflowTypes";
import {
  getErrorCode,
  getErrorDetail,
  getUploadTypeRejection,
} from "@/util/getErrorDetail";
import { reviewBaselineFromSaveData } from "@/routes/workflows/editor/workflowVersionFromSaveData";
import { describeRecordedAction } from "@/routes/workflows/workflowBlockUtils";
import {
  isBlockItem,
  type WorkflowRunBlock,
  WorkflowRunTimelineItem,
} from "@/routes/workflows/types/workflowRunTypes";
import { toast } from "@/components/ui/use-toast";
import { getSseClient } from "@/api/sse";
import {
  ConnectedAccountChoice,
  EmberAttachedFile,
  EmberCancelRequest,
  EmberProposalMetadata,
  EmberInFlightTurn,
  EmberProposalRunFacts,
  EmberCancelSource,
  EmberChatHistoryMessage,
  EmberMessageFeedback,
  EmberMessageFeedbackRating,
  EmberMessageFeedbackResponse,
  EmberChatHistoryResponse,
  EmberDesignEndUpdate,
  EmberDesignStartUpdate,
  EmberProcessingUpdate,
  EmberStreamErrorUpdate,
  EmberStreamResponseUpdate,
  EmberToolCallUpdate,
  EmberToolResultUpdate,
  EmberCondensingUpdate,
  EmberNarrationUpdate,
  EmberBlockProgressUpdate,
  EmberRunStartedUpdate,
  EmberTestBrowserStartingUpdate,
  EmberRunOutcomeUpdate,
  EmberTurnStartUpdate,
  EmberWorkflowDraftUpdate,
  EmberCodegenProgressUpdate,
  EmberCredentialRequiredUpdate,
  EmberCredentialGenerateResult,
  EmberCredentialResponseResult,
  ManagedAddressSetup,
  EmberCredentialPauseResolvedUpdate,
  CredentialSiteAnswer,
  CredentialSiteQuestion,
  EmberTitleUpdate,
  EmberChatSender,
  EmberChatRequest,
  EmberChatSummary,
  EmberClearProposedWorkflowRequest,
  EmberApplyProposedWorkflowRequest,
  EmberAudioUploadResponse,
  QuestionInteraction,
  SkillWriteReview,
  WorkflowCopyReview,
  QuestionResponse,
  EmberQuestionRequired,
  EmberQuestionResolved,
  EmberProductAction,
  EmberSteerMessage,
  EmberSteerDeliveredUpdate,
  EmberSteerRequest,
  EmberScreenshotUpdate,
  EMBER_API_PREFIX,
  emberChatIdOf,
  emberChatMessageIdOf,
  type EmberRunningBrowserSelection,
} from "./emberTypes";
import { EMBER_EVENTS } from "./emberEvents";
import { EmberHistory } from "./EmberHistory";
import { AutoAcceptChip } from "./AutoAcceptChip";
import { PendingGoalChangesCard } from "./PendingGoalChangesCard";
import {
  TEMPLATE_GUIDANCE_MESSAGE_ID,
  TEMPLATE_INPUTS_MESSAGE_ID,
} from "../templateGuidance";
import { CopyInputsCard } from "./cards/TemplateInputsCard";
import { useMountEffect } from "@/hooks/useMountEffect";
import { SelectedBlockChip } from "./SelectedBlockChip";
import { readSelectedBlockLabel } from "./selectedBlockLabel";
import { selectAutoBoundReceiptIndexes } from "./autoBoundReceiptIndexes";
import { shouldWaitForLiveBrowser } from "./browserReadiness";
import {
  QueuedPromptReason,
  appendQueuedText,
  resolveDrainAction,
  resolveSendAction,
} from "./sendQueue";
import { shouldAutoApplyWorkflowResponse } from "./proposalDisposition";
import {
  AnchoredTurnItem,
  InstantAckPlaceholder,
  NarrativeView,
} from "./NarrativeView";
import { AgentStepCallsLoaderContext } from "./agentStepCallsLoader";
import { credentialAnchorToolCallId } from "./turnCardPlacement";
import { EmberMarkdown } from "./EmberMarkdown";
import { FeedbackRefusedError } from "@/components/feedback/FeedbackRefusedError";
import { FeedbackThumbs } from "@/components/feedback/FeedbackThumbs";
import {
  EmberWorkingStatus,
  type EmberComposerStatus,
} from "./EmberWorkingStatus";
import { QueuedMessageStrip } from "./QueuedMessageStrip";
import { ScreenshotThumbnail } from "./ScreenshotThumbnail";
import { SteerReceipt } from "./SteerReceipt";
import {
  useRunLifecycleAnnouncements,
  type WatchedTurnRun,
} from "./useRunLifecycleAnnouncements";
import {
  fetchWorkflowRunById,
  useWorkflowRunQuery,
} from "../hooks/useWorkflowRunQuery";
import {
  blankedHeadersToast,
  convertForDuplicate,
} from "../hooks/useWorkflowRowActions";
import { runIsLogicallyFinal } from "@/routes/workflows/workflowRun/runRetryState";
import { useHistoryLoad } from "./useHistoryLoad";
import { ConfirmCard, shouldShowConfirmCard } from "./cards/ConfirmCard";
import {
  ConnectedAccountChoiceCard,
  ConnectedAccountChoiceMarker,
} from "./cards/ConnectedAccountChoiceCard";
import {
  AccountGroupCancelReceipt,
  AccountGroupResumeReceipt,
  AccountGroupReceiptCard,
} from "./cards/AccountGroupReceiptCard";
import {
  AccountGroupCancelCard,
  AccountGroupResumeCard,
  AccountGroupReviewCard,
} from "./cards/AccountGroupReviewCard";
import {
  CredentialDeleteReceipt,
  CredentialDeleteReviewCard,
} from "./cards/CredentialDeleteCard";
import { CredentialReceipt, QuestionReceipt } from "./cards/QuestionReceipt";
import {
  SkillWriteReceipt,
  SkillWriteReviewCard,
} from "./cards/SkillWriteCard";
import {
  WorkflowCopyReceipt,
  WorkflowCopyReviewCard,
  type CreateWorkflow,
} from "./cards/WorkflowCopyCard";
import { SkillToken } from "./SkillToken";
import {
  pickedSkill as pickedSkillOfTurn,
  skillSave,
  skillSaves,
} from "./usedSkills";
import {
  QUESTION_CARD_ID,
  QUESTION_DETAIL_ID,
  QUESTION_PROMPT_ID,
  CredentialQuestionCard,
  QuestionCard,
  QuestionTray,
  type InlineCredentialStep,
} from "./cards/QuestionTray";
import { useQuestionStepper } from "./useQuestionStepper";
import { questionLayout, useQuestionCardVisible } from "./questionLayout";
import { copyAnswerFailure, isPlainQuestion } from "./cards/questionAnswers";
import { WorkPlanCard } from "./cards/WorkPlanCard";
import { chatShowsRunGroup } from "./cards/runGroup";
import { nextAnsweringMessage, previousAskingMessage } from "./cardAdjacency";
import { composerPlaceholder } from "./composerPlaceholder";
import {
  CredentialRecoveryHistoryError,
  ensureCredentialRecoveryToken,
  readCredentialRecoveryHistory as readCredentialRecoveryHistoryRequest,
  type CredentialRecoveryHistoryResponse,
} from "./credentialRecovery";
import { connectedAccountChoiceLabel } from "./cards/connectedAccountChoiceLabel";
import { shouldShowDiffCard } from "./cards/DiffCard";
import {
  ReviewGateCard,
  getPendingReviewGateVerdict,
  getReviewGateVerdict,
  proposalUsesGmail,
} from "./cards/ReviewGateCard";
import { TURN_ROW_INSET } from "./cards/cardLayout";
import {
  codeBlockSources,
  useCodeBlockWarnings,
} from "../editor/nodes/CodeBlockNode/useCodeBlockWarnings";
import { CardFooter, CardHeader, EmberCard } from "./cards/cardChrome";
import { type AttentionTrayPresentation } from "./cards/AttentionTray";
import { showsRunOutput, TestRunOutputCard } from "./cards/TestRunOutputCard";
import { ConnectionCard } from "./cards/ConnectionCard";
import { TriggerCreatedCard } from "./cards/TriggerCreatedCard";
import { LiveNextStepCard } from "./cards/LiveNextStepCard";
import { useNextStepStore } from "./nextStepStore";
import { useNextStepTurn } from "./useNextStepTurn";
import {
  type EmberSkillPicker,
  noAuthoringMachine,
  usePageSlots,
} from "@/store/PageSlots";
import {
  CredentialAskMarker,
  CredentialCard,
  type CredentialRequiredFrame,
  type CredentialRequiredReason,
  type CredentialPauseHistorical,
  type CredentialStepPresentation,
  type OneTimeCodeOffer,
  type ResolvedCredentialCopy,
  resolvedCredentialCopy,
  UPDATE_ASK_REASONS,
} from "./cards/CredentialCard";
import {
  AgentStepCallSummary,
  EmberBlockActionsEvent,
  EMPTY_NARRATIVE,
  connectionCardKey,
  NarrativeEvent,
  RecordedActionSummary,
  TurnNarrativeState,
  TurnScreenshot,
  activityMayBeTrimmed,
  applyNarrativeEvent,
  hydrateHistoryNarrative,
  hydrateNarrativeFromPayload,
  notConfirmedOutcome,
  parseCredentialPause,
  parseUtcIsoMs,
  RUN_TOOLS,
  toolCallIdOf,
} from "./narrativeState";
import { computeFollowSignature, useStickToBottom } from "./useStickToBottom";
import { useTurnActivityChange } from "./useTurnActivityChange";
import { useSpeechToTextField } from "@/hooks/useSpeechToTextField";
import { SpeechInputButton } from "@/components/SpeechInputButton";
import { cn, formatElapsedSeconds, parseServerStamp } from "@/util/utils";
import {
  BROWSER_START_FAILURE_MESSAGES,
  type BrowserStartFailure,
  BrowserStartFailureActions,
} from "@/routes/workflows/studio/browserStartFailure";
import { ControlTooltip } from "@/routes/workflows/studio/ControlTooltip";
import {
  searchWithEmberBrowserFocus,
  searchWithEmberBrowserReleased,
  searchWithoutRun,
  useSwitchStudioRun,
} from "@/routes/workflows/studio/runSwitchNavigation";
import { searchWithSystemBlockFocus } from "@/routes/workflows/editor/hooks/useSelectedBlockUrlSync";
import { getLocalTimezone } from "@/routes/workflows/editor/panels/schedulePanel/cronUtils";
import { studioPanelId } from "@/routes/workflows/studio/constants";
import {
  liveLocationState,
  liveSearch,
} from "@/routes/workflows/studio/liveSearch";
import {
  inDesktopApp,
  STUDIO_CHAT_PARAM,
  toReadableSearch,
} from "@/routes/workflows/studio/panes";
import {
  useOpenTriggers,
  useStudioPanes,
} from "@/routes/workflows/studio/useStudioPanes";
import { useStudioPaneDefaults } from "@/routes/workflows/studio/StudioPaneDefaultsContext";
import { useStudioShellContext } from "@/routes/workflows/studio/StudioShellContext";
import {
  sopAttachmentDraft,
  stageSopFile,
} from "@/routes/workflows/editor/workspaceAuthoringActions";
import { useWorkflowBlockSearchStore } from "@/store/WorkflowBlockSearchStore";
import { resolveTimelineBlockJumpNodeId } from "@/routes/workflows/studio/runview/timelineBlockJump";
import {
  type AgentStepTrailEntry,
  agentStepCallActions,
  agentStepTrail,
  toolCallHeadline,
  toolCallTitle,
} from "@/routes/workflows/studio/agentStepTrail";
import { statusIsNotFinalized } from "@/routes/tasks/types";
import { TooltipProvider } from "@/components/ui/tooltip";
import { useLogging } from "@/hooks/useLogging";
import { getEmberFailureLogFields } from "./emberFailureLogFields";
import { captureChatScope, type ChatScopeRefs } from "./chatReadScope";
import { useEmberProposalStore } from "@/store/EmberProposalStore";
import { useEmberCreatedTriggersStore } from "@/store/EmberCreatedTriggersStore";
import { safeHttpUrl } from "@/util/httpUrl";
import { useDemonstrationRecorder } from "./useDemonstrationRecorder";
import {
  DemonstrationModeDialog,
  type DemonstrationMode,
} from "./DemonstrationModeDialog";
import { demonstrateTaskHint, useDemonstratesComputer } from "./macRecording";
import {
  DemonstrationFileMarker,
  DemonstrationFileTray,
} from "./cards/DemonstrationFileTray";

// Cap on retained per-turn snap-back snapshots. A typical session has a
// handful of turns; this ceiling guards a runaway long-running chat.
const MAX_TURN_SNAPSHOTS = 20;
// A stream that closes with no terminal frame is usually a lost client
// connection while the server handler runs on to persist the real reply, so the
// ladder is sized to the server's own turn budget rather than to a short wait.
// How long Turn off waits for a chat's in-flight Accepts before giving up and reporting failure, so an
// apply that never answers cannot leave that chat's gate without its Accept actions. Accept p95 is ~11s.
export const ACCEPT_SETTLE_CEILING_MS = 30_000;

type EmberFailureOperation =
  | "send_stream"
  | "history_load"
  | "chat_load"
  | "recovery_poll_gave_up"
  | "cancel"
  | "workflow_update"
  | "proposal_sync"
  | "queued_send"
  | "auto_send"
  | "resume_token";

export const REQUEST_CANCEL_TOKEN_KEY_PREFIX = "ember-request-cancel-token:";
// Read when the Ember key is absent: older bundles wrote this key.
export const LEGACY_REQUEST_CANCEL_TOKEN_KEY_PREFIX =
  "copilot-request-cancel-token:";

function storedRequestCancelToken(
  workflowId: string | undefined,
): string | null {
  try {
    return workflowId
      ? (sessionStorage.getItem(
          `${REQUEST_CANCEL_TOKEN_KEY_PREFIX}${workflowId}`,
        ) ??
          sessionStorage.getItem(
            `${LEGACY_REQUEST_CANCEL_TOKEN_KEY_PREFIX}${workflowId}`,
          ))
      : null;
  } catch {
    return null;
  }
}

async function readCredentialRecoveryHistory<
  T extends EmberChatHistoryResponse,
>(
  client: Pick<AxiosInstance, "get">,
  workflowId: string | undefined,
  config: AxiosRequestConfig,
  options?: { retryTransientFailure?: boolean },
): Promise<CredentialRecoveryHistoryResponse<T>> {
  let requestCancelToken = config.params?.request_cancel_token;
  let response = await readCredentialRecoveryHistoryRequest<T>(
    client,
    workflowId,
    config,
    options,
  );
  const token = storedRequestCancelToken(workflowId);
  if (
    !requestCancelToken &&
    token &&
    response.data.pending_credential_requests?.length &&
    emberChatIdOf(response.data)
  ) {
    // Scope correlation to the displayed pause, so an older request cannot
    // change which chat an ordinary workflow-history read opens.
    response = await readCredentialRecoveryHistoryRequest<T>(
      client,
      workflowId,
      {
        ...config,
        params: {
          ...config.params,
          ember_chat_id: emberChatIdOf(response.data),
          request_cancel_token: token,
        },
      },
      options,
    );
    requestCancelToken = token;
  }
  return {
    ...response,
    data: { ...response.data, request_cancel_token: requestCancelToken },
  };
}

async function requestWithin<T>(
  request: (signal: AbortSignal) => Promise<T>,
): Promise<T> {
  const controller = new AbortController();
  let timer: ReturnType<typeof setTimeout> | undefined;
  try {
    return await Promise.race([
      request(controller.signal),
      new Promise<never>((_resolve, reject) => {
        timer = setTimeout(() => {
          controller.abort();
          reject(new Error("Ember request timed out"));
        }, ACCEPT_SETTLE_CEILING_MS);
      }),
    ]);
  } finally {
    clearTimeout(timer);
  }
}

async function settledWithin(
  promise: Promise<unknown>,
  ms: number,
): Promise<boolean> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  try {
    return await Promise.race([
      promise.then(
        () => true,
        () => true,
      ),
      new Promise<boolean>((resolve) => {
        timer = setTimeout(() => resolve(false), Math.max(0, ms));
      }),
    ]);
  } finally {
    clearTimeout(timer);
  }
}

const RECOVERY_POLL_DELAYS_MS = [2_000, 3_000, 5_000, 8_000, 12_000, 20_000];
const RECOVERY_POLL_STEADY_MS = 30_000;
const IN_FLIGHT_DRAFT_POLL_MS = 5_000;
// Matches the server's check-back sweep, which opens a due turn about once a minute.
const CHECK_BACK_REREAD_MS = 60_000;
// The server's RECONCILE_ABANDON_AFTER_SECONDS is 1_320_000ms. The margin holds
// several 30s reads past it, so a turn whose reply was never persisted reaches
// both the read that produces its interrupted row and the later one that picks
// up the real reply if the turn finishes after all.
const RECOVERY_POLL_BUDGET_MS = 1_500_000;
const CANONICAL_READ_TIMEOUT_MS = 5_000;
// Matches the server's MANUAL_SIGN_IN_CLAIM_SECONDS, which bounds a Generate and save.
const REGISTRATION_SAVE_WINDOW_MS = 120_000;
// Silence after dictated speech that ends one spoken demonstration note.
const DICTATED_NOTE_PAUSE_MS = 1_500;
const REGISTRATION_SAVE_POLL_MS = 2_000;
const INTERRUPTED_TERMINAL_REASON = "interrupted";
// Taking the Ember lock under a save, YAML commit or Accept would toast.
const editorBusyForEmberLock = (
  state: ReturnType<typeof useWorkflowYamlEditorStore.getState>,
) =>
  state.commitInProgress ||
  state.authoringInProgress ||
  state.emberAcceptance !== null;

// Only an older backend writes an interrupted row a late reply may still replace.
const isReplaceableInterruptedRow = (
  outcome: EmberChatHistoryMessage["turn_outcome"],
): boolean =>
  outcome?.terminal_reason === INTERRUPTED_TERMINAL_REASON &&
  outcome.interrupted_row_final !== true;
const SEND_FAILED_MESSAGE = "Sorry, I encountered an error. Please try again.";
// The server refuses Ember with this code; its detail is the sentence for the person.
const EMBER_OFF_CODE = "ember_off";
// A severed stream is usually the client losing the network, so recovery reads
// fail too. Few enough that an offline user gets the plain failure back in
// seconds; more than one so a single blip does not end a live recovery.
const RECOVERY_POLL_FAILURE_CEILING = 3;
// Reads spent watching for the real reply to replace an interrupted row. A turn
// cancelled operationally never produces one, so this is bounded well short of
// the budget.
const RECOVERY_POLL_SUPERSEDE_READS = 4;
// Says only what is true: the composer stays enabled while this is showing, so
// it must not claim a retry is being held back.
const RECOVERY_IN_PROGRESS_MESSAGE =
  "The connection dropped, so Ember is checking whether this turn finished.";
const TEST_END_TO_END_PROMPT = "Test this workflow end to end.";
const demonstrationStartText = (demonstratesComputer: boolean) =>
  `Show the agent what to do step-by-step as if you were doing it yourself${demonstratesComputer ? "" : " in the browser on the right"}.`;
const demonstrationDoneText = (demonstratesComputer: boolean) =>
  `I've shown you the task${demonstratesComputer ? "" : " in the browser"}. Build a workflow that does it.`;
// A display-only instruction from Ember's side; Done turns this same row into the user's sent message.
const demonstrationStartMessage = (
  id: string,
  demonstratesComputer: boolean,
): ChatMessage => ({
  id,
  sender: "ai",
  content: demonstrationStartText(demonstratesComputer),
  kind: "status_notice",
});
const RESTART_CHOICE_ID = "restart";
// The recorder asks this, not a turn, so its answer goes to the recorder.
const restartQuestionFor = (credentialId: string): QuestionInteraction => ({
  interaction_id: `demonstration-restart:${credentialId}`,
  turn_id: "",
  tool_call_id: "",
  parts: [
    {
      part_id: "browser",
      prompt:
        "This login has its own IP address, and this browser uses a different one. The website may block the sign-in. Restart the browser with the login's address? The page opens again and your recorded steps stay, but you'll have to type and sign in again.",
      choices: [
        {
          choice_id: RESTART_CHOICE_ID,
          text: "Restart the browser",
          recommended: true,
        },
        { choice_id: "keep", text: "Keep this browser" },
      ],
    },
  ],
  status: "pending",
  response: null,
  created_at: "",
  resolved_at: null,
});
const diagnoseRunReceipt = (runId: string) =>
  `Diagnose run ${runId} and repair the workflow.`;
function isCancelledTurn(
  terminalReason: string | null | undefined,
  narrative: TurnNarrativeState | undefined,
): boolean {
  return (
    terminalReason === "cancel" ||
    terminalReason === "user_cancelled" ||
    narrative?.cancelled === true
  );
}

// diagnose_run opens the turn with a server-authored receipt.
const isProductAuthoredAction = (action: ArmedProductAction | null): boolean =>
  action?.action === "diagnose_run";

type ArmedProductAction =
  | { action: "test_end_to_end"; workflowRunId?: undefined; nonce?: undefined }
  | { action: "diagnose_run"; workflowRunId: string; nonce?: undefined }
  | {
      action: "demonstrate";
      workflowRunId?: undefined;
      nonce?: undefined;
      demonstrationId: string;
      demonstrationItems: string[];
    };

function demonstrationItemsFromPayload(
  payload: Record<string, unknown> | null | undefined,
): string[] | undefined {
  const items = payload?.demonstrationItems;
  return Array.isArray(items) && items.every((item) => typeof item === "string")
    ? items
    : undefined;
}

// Cadence for re-fetching a live test run's recorded actions. Mirrors the
// backend block-status poll (5s) closely enough to surface rows soon after
// they land without hammering the timeline endpoint.
const RECORDED_ACTIONS_POLL_INTERVAL_MS = 2500;

function recordedActionOutput(
  action: ActionsApiResponse,
): Record<string, unknown> | null {
  const output = action.output;
  if (!output || typeof output !== "object" || Array.isArray(output)) {
    return null;
  }
  return output as Record<string, unknown>;
}

// A code block records an error raised outside any page call as a failed
// null_action whose output carries `code_line`, even when the line is unknown.
function isCodeErrorAction(action: ActionsApiResponse): boolean {
  const output = recordedActionOutput(action);
  return (
    action.action_type === ActionTypes.NullAction &&
    action.status === Status.Failed &&
    output !== null &&
    "code_line" in output
  );
}

function toRecordedActionSummary(
  action: ActionsApiResponse,
): RecordedActionSummary {
  const output = recordedActionOutput(action);
  const codeError = isCodeErrorAction(action);
  const codeLine = codeError ? output?.code_line : null;
  const durationMs = output?.duration_ms;
  const failed = action.status === Status.Failed;
  return {
    actionId: action.action_id,
    label: getReadableActionType(
      action.action_type,
      codeError ? { nullActionLabel: "Code error" } : {},
    ),
    // The chat has no workflow definition in scope, so rows resolve from the action
    // itself; the run-view timeline additionally matches the definition's step text.
    // A code error's description only restates its line, and a failure's
    // response is shown in full under the row, so neither repeats as the summary.
    summary: codeError
      ? null
      : describeRecordedAction(
          failed ? { ...action, response: null } : action,
          null,
        ),
    durationMs: typeof durationMs === "number" ? durationMs : null,
    failed,
    codeLine: typeof codeLine === "number" ? codeLine : null,
    response: failed ? action.response?.trim() || null : null,
  };
}

function callState(entry: AgentStepTrailEntry): AgentStepCallSummary["state"] {
  if (entry.running) return "running";
  if (entry.status === Status.Completed) return "completed";
  if (entry.status === Status.Skipped || entry.status === Status.Canceled) {
    return "skipped";
  }
  return "failed";
}

function toAgentStepCallSummary(
  step: WorkflowRunBlock,
  entry: AgentStepTrailEntry,
): AgentStepCallSummary {
  const { call } = entry;
  const state = callState(entry);
  const startedMs = parseUtcIsoMs(call.started_at);
  const finishedMs = parseUtcIsoMs(call.finished_at);
  const failedAction =
    state === "failed"
      ? agentStepCallActions(step, call)
          .filter((action) => action.status === Status.Failed)
          .pop()
      : undefined;
  return {
    actionId: `${step.workflow_run_block_id}#${call.index}`,
    label: `#${call.index} ${toolCallTitle(call)}`,
    summary: toolCallHeadline(call) || null,
    durationMs:
      startedMs !== null && finishedMs !== null ? finishedMs - startedMs : null,
    failed: state === "failed",
    codeLine: null,
    response: failedAction?.response?.trim() || null,
    state,
    childWorkflowRunBlockId:
      entry.child?.block.workflow_run_block_id ??
      call.child_workflow_run_block_id ??
      null,
  };
}

// Timeline items nest branch/loop children; walk the whole tree so a
// conditional or loop body's blocks are not missed.
function collectTimelineBlockActions(
  items: ReadonlyArray<WorkflowRunTimelineItem>,
): Array<{
  workflowRunBlockId: string;
  actions: ActionsApiResponse[];
  calls?: AgentStepCallSummary[];
  finished: boolean;
}> {
  const out: Array<{
    workflowRunBlockId: string;
    actions: ActionsApiResponse[];
    calls?: AgentStepCallSummary[];
    finished: boolean;
  }> = [];
  for (const item of items) {
    if (isBlockItem(item)) {
      const block = item.block;
      out.push({
        workflowRunBlockId: block.workflow_run_block_id,
        actions: block.actions ?? [],
        calls:
          block.block_type === "agent_step"
            ? agentStepTrail(block, item.children).map((entry) =>
                toAgentStepCallSummary(block, entry),
              )
            : undefined,
        finished:
          block.status !== null &&
          !statusIsNotFinalized({ status: block.status }),
      });
    }
    if (item.children.length > 0) {
      out.push(...collectTimelineBlockActions(item.children));
    }
  }
  return out;
}

// Build's color emoji is flattened to a tone-adaptive monochrome silhouette so
// it reads cleanly on the dark UI.

// What the arming gate is actually for: the second click of a double-tap on Send, which
// lands on the morphed control a moment later. That is a sub-second gesture, so the
// window is sized to it — long enough to swallow the stray click, short enough that the
// visible Stop is not dead while a turn hangs. The first frame arms sooner and clears it.
const STOP_ARM_DOUBLE_TAP_MS = 500;
const DEFERRED_DEMONSTRATION_POLL_MS = 500;

const DELETION_STOP_BLOCKED_REASON =
  "Stop unavailable until the credential deletion finishes";
const STOP_UNCONFIRMED_NOTICE =
  "I sent the stop, but couldn't confirm what this turn recorded. Reload to see the turn's own report.";

// The request itself failed, so the stop never reached the backend and the turn may
// still be running. Saying "I sent the stop" here would claim something that did not happen.
const STOP_NOT_SENT_NOTICE =
  "I couldn't send the stop. Reload to see what this turn recorded.";

function findRecoveredRow(
  history: EmberChatHistoryMessage[],
  turnId: string,
  untaggedBaseline: number | null,
): EmberChatHistoryMessage | null {
  const byTurnId = history.find(
    (message) =>
      message.sender === "ai" &&
      message.turn_outcome?.copilot_turn_id === turnId,
  );
  if (byTurnId) {
    return byTurnId;
  }
  // turn_outcome is optional on a persisted row, so a reply written without one
  // carries no id to match. The baseline is a server stamp so both sides of this
  // comparison come from the same clock; a client clock here let skew adopt
  // another turn's row or suppress our own.
  if (untaggedBaseline === null) {
    return null;
  }
  const last = history[history.length - 1];
  if (!last || last.sender !== "ai" || last.turn_outcome?.copilot_turn_id) {
    return null;
  }
  return parseServerStamp(last.created_at) > untaggedBaseline ? last : null;
}

export function ConvoAggregatePill({
  messages,
  isInFlight,
  hasPendingQuestion = false,
}: {
  messages: ChatMessage[];
  isInFlight: boolean;
  hasPendingQuestion?: boolean;
}) {
  const turnsWithNarrative = messages.filter(
    (m) => m.sender === "ai" && m.narrative,
  );
  if (turnsWithNarrative.length < 2) return null;
  let earliestMs: number | null = null;
  let latestMs: number | null = null;
  for (const m of turnsWithNarrative) {
    const startMs = parseUtcIsoMs(m.narrative?.startedAt);
    if (startMs !== null) {
      earliestMs =
        earliestMs === null ? startMs : Math.min(earliestMs, startMs);
    }
    const endMs =
      parseUtcIsoMs(m.narrative?.endedAt) ?? parseUtcIsoMs(m.timestamp);
    if (endMs !== null) {
      latestMs = latestMs === null ? endMs : Math.max(latestMs, endMs);
    }
  }
  const elapsedLabel =
    earliestMs !== null && latestMs !== null && latestMs > earliestMs
      ? formatElapsedSeconds(latestMs - earliestMs)
      : null;
  // An interrupted or user-cancelled turn carries terminal "error" without having
  // failed, so the session pill applies the same guard as the per-turn chip.
  const anyError = turnsWithNarrative.some(
    (m) => m.narrative?.terminal === "error" && !m.narrative?.cancelled,
  );
  const awaitingUser = hasPendingQuestion;
  // awaitingUser outranks anyError, which is session-wide: a question asked
  // after a failed build test is what the user acts on next.
  const status = isInFlight
    ? "In flight"
    : awaitingUser
      ? "Waiting on you"
      : anyError
        ? "Halted"
        : "Done";
  const dotClass = isInFlight
    ? "bg-blue-400"
    : awaitingUser
      ? "bg-amber-400"
      : anyError
        ? "bg-rose-400"
        : "bg-emerald-400";
  return (
    <div className="flex justify-center pb-1">
      <span className="inline-flex items-center gap-2 rounded-full border border-border bg-slate-elevation1/60 px-3 py-0.5 text-[11px] text-tertiary-foreground">
        <span
          aria-hidden="true"
          className={`inline-block h-1.5 w-1.5 rounded-full ${dotClass}`}
        />
        {turnsWithNarrative.length} turns
        {elapsedLabel ? ` · ${elapsedLabel} elapsed` : ""}
        {" · "}
        {status}
      </span>
    </div>
  );
}

export interface ChatMessage {
  id: string;
  sender: EmberChatSender;
  content: string;
  timestamp?: string;
  // frozen narrative-bubble state captured at terminal RESPONSE
  // so the per-block cards persist as the user scrolls back through past
  // turns. Live in-flight narrative is rendered separately at the bottom.
  narrative?: TurnNarrativeState;
  // FE-synthetic rows (never persisted, never sent to the LLM).
  kind?:
    | "run_lifecycle"
    | "status_notice"
    | "template_inputs"
    | "initial_handoff";
  recoveryTurnId?: string;
  attachedFiles?: EmberAttachedFile[];
  // The skill the user picked with "/" for this message.
  skillName?: string;
  demonstrationItems?: string[];
  // Persisted row id, known after a history load or a feedback write; a live turn is rated by turnId.
  messageId?: string;
  feedback?: EmberMessageFeedback | null;
}

const VIDEO_ATTACHMENT_EXTENSIONS = [".mp4", ".webm", ".mov"] as const;
const ATTACHMENT_EXTENSIONS = [
  ".csv",
  ".xlsx",
  ".xls",
  ".pdf",
  ".docx",
  ".png",
  ".jpg",
  ".jpeg",
  ".gif",
  ".bmp",
  ".webp",
  ".tiff",
  ".tif",
  ...VIDEO_ATTACHMENT_EXTENSIONS,
] as const;
const ATTACHMENT_ACCEPT = ATTACHMENT_EXTENSIONS.join(",");
// Mirrors MAX_ATTACHED_FILES_PER_MESSAGE on the chat request.
const ATTACHMENT_COUNT_LIMIT = 20;

function isSupportedAttachment(file: File): boolean {
  const filename = file.name.toLowerCase();
  return ATTACHMENT_EXTENSIONS.some((extension) =>
    filename.endsWith(extension),
  );
}

function isVideoAttachment(file: File): boolean {
  const filename = file.name.toLowerCase();
  return VIDEO_ATTACHMENT_EXTENSIONS.some((extension) =>
    filename.endsWith(extension),
  );
}

function normalizeHttpUrl(value: string): string | null {
  const trimmed = value.trim();
  return safeHttpUrl(
    /^[a-z][a-z\d+.-]*:\/\//i.test(trimmed) ? trimmed : `https://${trimmed}`,
  );
}

function hasFileDragPayload(dataTransfer: DataTransfer): boolean {
  return Array.from(dataTransfer.types).includes("Files");
}

function sameFileIds(turnFileIds: string[] | undefined, fileIds: string[]) {
  return (
    turnFileIds !== undefined &&
    turnFileIds.length === fileIds.length &&
    fileIds.every((fileId) => turnFileIds.includes(fileId))
  );
}

// An in-flight or failed upload has no file id yet, so it is tracked beside the resolved ones.
type PendingAttachment = {
  localId: string;
  filename: string;
  status: "uploading" | "error";
  error?: string;
};

function AttachmentChip({
  filename,
  available,
  status,
  error,
  onRemove,
}: {
  filename: string;
  available?: boolean;
  status?: "uploading" | "error";
  error?: string;
  onRemove?: () => void;
}) {
  const unusable = status === "error" || available === false;
  return (
    <span
      className={cn(
        "flex max-w-[220px] items-center gap-1.5 rounded-md border px-2 py-1 text-[11.5px]",
        unusable
          ? "border-destructive/40 text-destructive"
          : "border-white/10 bg-slate-elevation3 text-muted-foreground",
      )}
    >
      {status === "uploading" ? (
        <ReloadIcon className="h-3 w-3 shrink-0 animate-spin" />
      ) : unusable ? (
        <ExclamationTriangleIcon className="h-3 w-3 shrink-0" />
      ) : (
        <FileIcon className="h-3 w-3 shrink-0" />
      )}
      <span className="min-w-0 flex-1 truncate" title={filename}>
        {filename || "Unnamed file"}
      </span>
      {available === false ? (
        <span className="shrink-0 text-[10px]">no longer available</span>
      ) : null}
      {status === "error" && error ? (
        <span className="shrink-0 text-[10px]">{error}</span>
      ) : null}
      {onRemove ? (
        <button
          type="button"
          onClick={onRemove}
          aria-label={`Remove ${filename}`}
          className="shrink-0 rounded p-0.5 hover:bg-accent hover:text-accent-foreground"
        >
          <Cross2Icon className="h-3 w-3" />
        </button>
      ) : null}
    </span>
  );
}

const CONNECTION_ID_PATTERN = /^(goac|moac|ngc)_[A-Za-z0-9]+$/;

function connectedAccountSelectionReceipt(
  messages: ChatMessage[],
  index: number,
  cardAccounts: Readonly<Record<string, ConnectedAccountChoice>>,
): string | null {
  const message = messages[index];
  const prior = previousAskingMessage(messages, index);
  if (
    message?.sender !== "user" ||
    prior?.sender !== "ai" ||
    !prior.narrative
  ) {
    return null;
  }
  const choices = prior.narrative.connectedAccountChoices;
  const selected = choices.find(
    (choice) => choice.connection_id === message.content,
  );
  if (selected) {
    return `Selected ${bidiIsolate(selected.name)} (${connectedAccountChoiceLabel(selected, choices)})`;
  }
  // A connection card lists accounts made after its turn ended, which no stored choice set holds; the card names
  // the one it shows as picked.
  if (
    prior.narrative.connectionCards.length > 0 &&
    CONNECTION_ID_PATTERN.test(message.content)
  ) {
    const shown = cardAccounts[message.content];
    return shown
      ? `Selected ${bidiIsolate(shown.name)}${shown.email_address ? ` (${shown.email_address})` : ""}`
      : `Selected connection …${message.content.slice(-8)}`;
  }
  return null;
}

const getLatestDiffCardTurnId = (messages: ChatMessage[]): string | null => {
  for (let index = messages.length - 1; index >= 0; index -= 1) {
    const narrative = messages[index]?.narrative;
    if (narrative?.turnId && shouldShowDiffCard(narrative)) {
      return narrative.turnId;
    }
  }
  return null;
};

const ACCEPT_IN_FLIGHT_SAVE_REASON = "Ember is saving your accepted changes.";

const DETACHED_GATE_RECEIPT = "detached";

const ACCEPT_SAVED_NOT_SHOWN_SAVE_REASON =
  "Ember saved this change but the editor couldn't load it, so saving now would write an older workflow over it.";

const ACCEPT_UNCONFIRMED_SAVE_REASON =
  "Ember couldn't confirm whether an Accept already saved. Use Try again on the review gate first.";

const WORKFLOW_CLAIMED_SAVE_REASON =
  "Another change to this workflow is being saved right now. Reload the page before saving, so you don't overwrite it \u2014 reloading discards unsaved canvas edits.";

const PROPOSAL_CHANGED_SAVE_REASON =
  "This workflow changed after Ember staged its proposal, so this canvas may be out of date. Reload the page before saving, so you don't overwrite that change \u2014 reloading discards unsaved canvas edits.";

const ACCEPT_STALE_CANVAS_SAVE_REASON =
  "Ember couldn't confirm an earlier Accept, so this canvas may be out of date. Saving it could overwrite newer changes \u2014 reload the page first, which discards unsaved canvas edits.";
const getLatestDiffCardTurnIdFromHistory = (
  messages: EmberChatHistoryMessage[],
): string | null => {
  for (let index = messages.length - 1; index >= 0; index -= 1) {
    const message = messages[index];
    const narrative = hydrateHistoryNarrative(
      message?.narrative_payload,
      message?.turn_outcome,
    );
    if (narrative?.turnId && shouldShowDiffCard(narrative)) {
      return narrative.turnId;
    }
  }
  return null;
};

const getPendingProposalFromHistory = (
  data: EmberChatHistoryResponse,
  acceptedTurnIds: ReadonlySet<string>,
): { proposal: WorkflowApiResponse | null; turnId: string | null } => {
  if (!data.proposed_workflow) {
    return { proposal: null, turnId: null };
  }
  const turnId =
    data.proposed_workflow_metadata?.owner_turn_id ??
    getLatestDiffCardTurnIdFromHistory(data.chat_history);
  return turnId && acceptedTurnIds.has(turnId)
    ? { proposal: null, turnId: null }
    : { proposal: data.proposed_workflow, turnId };
};

// messages.length - 1 with any trailing run_lifecycle lines skipped, so
// proposal actions keep attaching to the last real turn.
const findLastTurnIndex = (messages: ChatMessage[]): number => {
  for (let index = messages.length - 1; index >= 0; index -= 1) {
    if (messages[index]?.kind !== "run_lifecycle") {
      return index;
    }
  }
  return -1;
};

// Locates the message owning a bypassed pending proposal so its gate keeps
// rendering actionable controls even after later turns push it up the thread.
const findLastIndexOfTurn = (
  messages: ChatMessage[],
  turnId: string,
): number => {
  for (let index = messages.length - 1; index >= 0; index -= 1) {
    if (messages[index]?.narrative?.turnId === turnId) {
      return index;
    }
  }
  return -1;
};

// Only "typed" text is added to by a later send; a programmatic message (account choice, block
// rebuild, armed action) is replaced, and a product receipt has no text to edit.
type QueuedPromptOrigin = "typed" | "programmatic" | "product";

type QueuedPrompt = {
  origin: QueuedPromptOrigin;
  selectedConnectedAccountId?: string;
  selectedSkillName?: string;
  id: string;
  content: string;
  reason: QueuedPromptReason;
  audioBlob?: Blob | null;
  idempotencyKey?: string;
  attachments?: EmberAttachedFile[];
};

// "Send now" delivers words only: audio and files ride on a turn's own request.
function canSendQueuedPromptNow(prompt: QueuedPrompt): boolean {
  return (
    prompt.origin === "typed" &&
    prompt.reason === "working" &&
    !prompt.audioBlob &&
    !prompt.attachments?.length &&
    !prompt.selectedSkillName
  );
}

function credentialContinueMessage(credentialId: string): string {
  return `Use the credential ${credentialId} — continue.`;
}

// The route's other 404 names a missing login, which a chat message cannot fix. The token 403 means a
// newer card in the same turn replaced this card's pause.
function endedCredentialPauseStatus(error: unknown): number | undefined {
  if (!isAxiosError(error)) return undefined;
  const status = error.response?.status;
  if (status === 409 || status === 410) return status;
  const detail = error.response?.data?.detail;
  if (typeof detail !== "string") return undefined;
  if (
    (status === 404 && detail.startsWith("No active credential pause")) ||
    (status === 403 && detail === "Invalid credential resume token")
  )
    return status;
  return undefined;
}

const COMPOSER_SKILL_ID = "ember-composer-skill";
const NO_SKILL_PICKER: EmberSkillPicker = {
  available: false,
  onKeyDown: () => false,
  list: null,
  inputProps: {},
};
const noSkillPicker = () => NO_SKILL_PICKER;

// A message sent into the running turn that its loop has not handed to the model yet.
type PendingSteer = {
  steerId: string;
  text: string;
  cancelToken: string;
  sentAt: string;
};

// A running turn this page shows from chat history rather than from its own stream.
type FollowedTurn = {
  turnId: string;
  chatId: string | null;
  cancelToken: string | null;
};

type SendOptions = {
  selectedConnectedAccountId?: string;
  selectedSkillName?: string;
  queuedMessageId?: string;
  optimisticMessageId?: string;
  skipQueue?: boolean;
  deferReservation?: boolean;
  audioBlob?: Blob | null;
  idempotencyKey?: string;
  attachments?: EmberAttachedFile[];
};

type EmberSsePayload =
  | EmberProcessingUpdate
  | EmberStreamResponseUpdate
  | EmberStreamErrorUpdate
  | EmberToolCallUpdate
  | EmberToolResultUpdate
  | EmberCondensingUpdate
  | EmberNarrationUpdate
  | EmberBlockProgressUpdate
  | EmberRunStartedUpdate
  | EmberTestBrowserStartingUpdate
  | EmberRunOutcomeUpdate
  | EmberTurnStartUpdate
  | EmberDesignStartUpdate
  | EmberDesignEndUpdate
  | EmberWorkflowDraftUpdate
  | EmberCodegenProgressUpdate
  | EmberTitleUpdate
  | EmberCredentialRequiredUpdate
  | EmberCredentialPauseResolvedUpdate
  | EmberQuestionRequired
  | EmberQuestionResolved
  | EmberSteerDeliveredUpdate
  | EmberScreenshotUpdate;

// The live pause frame is a structural superset of the card's frame; only
// reason needs narrowing (the card tolerates unknown tokens either way).
function liveFrameToCardFrame(
  frame: EmberCredentialRequiredUpdate,
): CredentialRequiredFrame {
  return { ...frame, reason: frame.reason as CredentialRequiredReason };
}

// Terminal-mode synthetic frame from the sparse narrative_payload signals.
// credentialPause wins over credentialPrompt so a paused-then-resolved turn
// shows one resolved card, not a receipt stacked with a fresh actionable
// prompt (the timeout/dedup case). "declined" → no card was ever shown.
function credentialCardFrameFor(
  turn: TurnNarrativeState,
): CredentialRequiredFrame | null {
  if (turn.credentialPause) {
    if (turn.credentialPause.outcome === "declined") return null;
    return {
      type: "credential_required",
      reason: (turn.credentialPrompt?.reason ??
        "workflow_credential_inputs_unbound") as CredentialRequiredReason,
    };
  }
  if (turn.credentialPrompt) {
    return {
      type: "credential_required",
      reason: turn.credentialPrompt.reason as CredentialRequiredReason,
    };
  }
  return null;
}

const EARLIER_PICK_CARD_FRAME: CredentialRequiredFrame = {
  type: "credential_required",
  reason: "workflow_credential_inputs_unbound",
};

// A co-occurring credential ask/pause owns this turn's credential UI and its
// credentialResolutions[turnId] entry; the auto-bind receipt would double up and
// mis-adopt that ask's resolution, so it defers whenever a card frame exists.
function autoBoundReceiptFor(
  message: ChatMessage,
): TurnNarrativeState["credentialAutoBound"] {
  const turn = message.narrative;
  if (message.sender !== "ai" || !turn || turn.turnId === null) return null;
  return credentialCardFrameFor(turn) ? null : turn.credentialAutoBound;
}

function historicalCredentialOutcome(
  pause: TurnNarrativeState["credentialPause"],
  pauseCardResolutions: Record<string, CredentialPauseHistorical>,
): CredentialPauseHistorical | undefined {
  if (!pause || pause.outcome === "declined") return undefined;
  const credentialId = pause.credentialId ?? undefined;
  const name =
    pause.name ??
    (credentialId
      ? Object.values(pauseCardResolutions).find(
          (resolution) => resolution.credentialId === credentialId,
        )?.name
      : undefined);
  return {
    outcome: pause.outcome,
    credentialId,
    name,
    siteAnswer: pause.siteAnswer,
    siteA: pause.siteA,
    siteB: pause.siteB,
    savedSites: pause.savedSites,
  };
}

type CredentialResolution = CredentialPauseHistorical & {
  name?: string;
  // Terminal connect auto-sent a "continue" turn — drives the receipt copy.
  continued?: boolean;
};

// Per turn: a login saved after the turn's card ended, sent to Ember as a message.
type LateSavedLogins = Record<string, { credentialId: string; name?: string }>;

// The server records an update card's answer as the turn's own only for a sign-in the user did
// themselves, a code they entered, or a login chosen on an email-setup card.
const answersTurnAsk = (
  reason: string,
  outcome: CredentialPauseHistorical["outcome"],
) =>
  !UPDATE_ASK_REASONS.includes(reason) ||
  outcome === "signed_in" ||
  outcome === "code_submitted" ||
  (reason === "credential_email_setup" && outcome === "connected");

const takesLateSavedLogin = (outcome: CredentialPauseHistorical["outcome"]) =>
  outcome === "timeout" || outcome === "user_message";

// A settled sign-in under its turn; `held` when it is the one the question card took as a step,
// null when that is not known.
type TrailingCredentialOutcome = {
  outcome: ResolvedCredentialCopy;
  held: boolean | null;
};

type TerminalCredentialAsk = {
  turnId: string;
  frame: CredentialRequiredFrame;
  localResolution: CredentialResolution | undefined;
  resolvedOutcome: CredentialPauseHistorical | undefined;
  canContinue: boolean;
};

// The actionable ask is only live on the tail message; a resolved receipt renders on any message so
// a scrolled-back turn keeps its outcome. A stranded ask (its auto-continue failed) stays actionable off-tail.
function terminalCredentialAskFor(
  message: ChatMessage,
  isLastMessage: boolean,
  credentialResolutions: Record<string, CredentialResolution>,
  pauseCardResolutions: Record<string, CredentialResolution>,
  strandedTerminalContinuations: ReadonlySet<string>,
  lateSavedLogins: LateSavedLogins,
): TerminalCredentialAsk | null {
  const turnId = message.narrative?.turnId ?? null;
  if (!message.narrative || turnId === null) return null;
  const frame = credentialCardFrameFor(message.narrative);
  if (!frame) return null;
  const localResolution = credentialResolutions[turnId];
  // The persisted pause verdict outranks the optimistic click, so a pick the server did not admit
  // never reads as connected; the click's name survives via pauseCardResolutions.
  const historical = historicalCredentialOutcome(
    message.narrative.credentialPause,
    pauseCardResolutions,
  );
  // The server never hears of a login saved after the card ended, so only this client can name it.
  const lateSave =
    historical && takesLateSavedLogin(historical.outcome)
      ? lateSavedLogins[turnId]
      : undefined;
  const resolvedOutcome =
    historical && lateSave
      ? {
          ...historical,
          credentialId: lateSave.credentialId,
          name: lateSave.name,
        }
      : (historical ?? localResolution);
  const canContinue =
    isLastMessage || strandedTerminalContinuations.has(turnId);
  if (!resolvedOutcome && !canContinue) return null;
  return { turnId, frame, localResolution, resolvedOutcome, canContinue };
}

// A reloaded message keeps its "/" pick only in the reply turn's load record.
function pickedSkillAnswering(messages: ChatMessage[], index: number) {
  const reply = nextAnsweringMessage(messages, index);
  return reply?.sender === "ai" && reply.narrative
    ? (pickedSkillOfTurn(reply.narrative) ?? undefined)
    : undefined;
}

function connectedAccountChoiceStateFor(
  messages: ChatMessage[],
  index: number,
) {
  const choices = messages[index]?.narrative?.connectedAccountChoices ?? [];
  const adjacentMessage = nextAnsweringMessage(messages, index);
  const selectedConnectionId =
    adjacentMessage?.sender === "user" &&
    choices.some((choice) => choice.connection_id === adjacentMessage.content)
      ? adjacentMessage.content
      : null;
  // Once any later conversation message exists, this account-choice turn is historical. Only an
  // exact structured selection may render a receipt; prose must never make the old card actionable
  // again between stream completion and the next assistant response.
  const hasUnconsumedAdjacentMessage =
    adjacentMessage !== undefined && selectedConnectionId === null;
  return {
    choices,
    adjacentMessage,
    selectedConnectionId,
    hasUnconsumedAdjacentMessage,
  };
}

// Append a resolution under its key (a turn or a card), capping the map with oldest-eviction like
// the sibling per-turn maps (turnSnapshots/turnOwnedRunIds). delete-then-set
// re-inserts an existing key as newest so an active one isn't evicted.
function withCappedResolution(
  prev: Record<string, CredentialResolution>,
  key: string,
  value: CredentialResolution,
): Record<string, CredentialResolution> {
  const next = { ...prev };
  delete next[key];
  next[key] = value;
  const keys = Object.keys(next);
  for (const key of keys.slice(
    0,
    Math.max(0, keys.length - MAX_TURN_SNAPSHOTS),
  )) {
    delete next[key];
  }
  return next;
}

const formatChatTimestamp = (value: string) => {
  let normalizedValue = value.replace(/\.(\d{3})\d*/, ".$1");
  if (!normalizedValue.endsWith("Z")) {
    normalizedValue += "Z";
  }
  return new Date(normalizedValue).toLocaleTimeString("en-US", {
    hour: "numeric",
    minute: "2-digit",
  });
};

interface MessageItemProps {
  message: ChatMessage;
  // The "/" pick shown before a user message's text.
  skillName?: string;
  footer?: React.ReactNode;
  // Replaces the timestamp with a spinner + cancel affordance while this
  // message is the currently-queued (not yet sent) prompt.
  queuedStatus?: { text: string; onCancel?: () => void } | null;
}

const MessageItem = memo(
  ({ message, skillName, footer, queuedStatus }: MessageItemProps) => {
    const queuedFooter = queuedStatus ? (
      <div className="mt-2 flex items-center gap-1.5 border-t border-white/10 pt-2 text-[11.5px] text-muted-foreground">
        <ReloadIcon className="h-3 w-3 shrink-0 animate-spin" />
        <span className="min-w-0 flex-1 truncate">{queuedStatus.text}</span>
        {queuedStatus.onCancel ? (
          <button
            type="button"
            onClick={queuedStatus.onCancel}
            title="Edit queued message"
            aria-label="Edit queued message"
            className="shrink-0 rounded p-0.5 text-muted-foreground hover:bg-accent hover:text-accent-foreground"
          >
            <Cross2Icon className="h-3 w-3" />
          </button>
        ) : null}
      </div>
    ) : null;
    if (message.sender === "user") {
      return (
        <div className="flex justify-end">
          <div className="max-w-[85%] rounded-xl border border-white/5 bg-slate-elevation4 px-3.5 py-2.5 text-[13.5px] leading-[1.5] text-foreground">
            {message.attachedFiles && message.attachedFiles.length > 0 ? (
              <div className="mb-2 flex flex-wrap justify-end gap-1.5">
                {message.attachedFiles.map((attached) => (
                  <AttachmentChip
                    key={attached.file_id}
                    filename={attached.filename}
                    available={attached.available}
                  />
                ))}
              </div>
            ) : null}
            <div className="flex items-end gap-2">
              <p className="min-w-0 flex-1 whitespace-pre-wrap [overflow-wrap:anywhere]">
                {skillName ? (
                  <>
                    <SkillToken name={skillName} />{" "}
                  </>
                ) : null}
                {message.content}
              </p>
              {!queuedStatus && message.timestamp ? (
                <span className="pointer-events-none shrink-0 rounded bg-slate-elevation1/70 px-1.5 py-0.5 text-[10px] text-muted-foreground">
                  {formatChatTimestamp(message.timestamp)}
                </span>
              ) : null}
            </div>
            {queuedFooter}
          </div>
        </div>
      );
    }
    if (message.sender === "product") {
      return (
        <div className="flex flex-col">
          <RunLifecycleLine content={message.content} />
          {queuedFooter}
        </div>
      );
    }
    return (
      <div className="group/turn flex flex-col gap-2">
        <div className="pl-1 text-[13px] leading-[1.55] text-foreground dark:text-slate-200">
          <EmberMarkdown text={message.content} />
        </div>
        {footer ? (
          <div className="flex flex-wrap gap-2 pl-1">{footer}</div>
        ) : null}
      </div>
    );
  },
);

// Studio-only run status line, distinct from ai prose: no bubble, no footer.
function RunLifecycleLine({ content }: { content: string }) {
  return (
    <div
      className="flex items-center gap-2 pl-1 text-xs text-muted-foreground"
      role="status"
      aria-live="polite"
    >
      <span
        aria-hidden="true"
        className="inline-block h-1.5 w-1.5 shrink-0 rounded-full bg-slate-500"
      />
      <span>{content}</span>
    </div>
  );
}

// `persisted` true = atomic accept (server already wrote new version); false/undefined = local edit.
// `applied` marks a turn's accepted terminal apply; drafts and snap-backs omit it.
export type WorkflowUpdateOptions = {
  persisted?: boolean;
  keepLocalGraph?: boolean;
  applied?: boolean;
  settings?: WorkflowSettings;
  // A mid-turn draft lands while the user may be renaming the agent, so its title is
  // applied only if nothing has named it yet. Discrete applies (accept, snap-back)
  // are authoritative and keep the force path.
  midTurnDraft?: boolean;
  // This workflow was read from the server IN THE SAME ACT as the apply, so the canvas it
  // installs is current. `persisted` does NOT imply this: it also marks a workflow held from an
  // earlier read and applied later, which is current only if nothing has written since. Opt-in
  // rather than opt-out, so a caller that cannot make the claim makes it by saying nothing.
  fresh?: boolean;
};

interface EmberChatProps {
  // No steps and no name of its own yet: its chat counts as empty before the history has loaded.
  isNewAgent?: boolean;
  organizationId?: string | null;
  captureProductEvent?: (
    event: string,
    properties: Record<string, unknown>,
  ) => void;
  captureEditorState?: () => EditorStateSnapshot | null;
  restoreEditorState?: (snapshot: EditorStateSnapshot) => RestoreResult;
  onWorkflowPersisted?: (workflowPermanentId: string) => void;
  onWorkflowUpdate?: (
    workflow: WorkflowApiResponse,
    options?: WorkflowUpdateOptions,
  ) => void;
  // settle runs the chat's own Accept / Reject, so the server proposal is
  // cleared with its revision check and a failure lands on the review gate. It
  // resolves false when the decision was refused and the comparison stays open.
  // baseline is the canvas as it stood when the proposal's turn was submitted
  // (null when no staged-draft snapshot survived, e.g. after a reload).
  onReviewWorkflow?: (
    workflow: WorkflowApiResponse,
    settle: (decision: "approve" | "reject") => Promise<boolean>,
    baseline: WorkflowApiResponse | null,
  ) => void;
  // parent receives the block label when the user clicks a block
  // card in the narrative bubble. The editor uses this to flash-highlight
  // the matching canvas node.
  onBlockSelect?: (blockLabel: string) => void;
  isOpen?: boolean;
  onClose?: () => void;
  onMessageCountChange?: (count: number) => void;
  onTurnActivityChange?: (active: boolean) => void;
  buttonRef?: React.RefObject<HTMLButtonElement>;
  liveBrowserSessionId?: string | null;
  workflowRunId?: string | null;
  requiresLiveBrowser?: boolean;
  isLiveBrowserReady?: boolean;
  browserStartFailure?: BrowserStartFailure | null;
  initialMessage?: string;
  /** Set when a template copy opens: what the agent does, above the card with its inputs. */
  templateGuidance?: string;
  onTemplateGuidanceShown?: () => void;
  /** Files uploaded before the handoff; sent with the initial message. */
  initialAttachments?: Array<EmberAttachedFile>;
  initialAction?: EmberProductAction;
  onInitialMessageConsumed?: () => void;
  onRequestOpen?: () => void;
  onRecordTask?: () => void;
  canRecordTask?: boolean;
  // The browser pane shows a run's browser, so a demonstration would record the hidden debug browser.
  runOwnsBrowser?: boolean;
  authoringUnavailableReason?: string | null;
  // Render as a docked panel (no float/drag/resize) instead of a floating window.
  docked?: boolean;
  // Render frameless — no border, background, or title; the header keeps only
  // the controls row. Only used when `docked`.
  chromeless?: boolean;
  // When docked, render into this element via a portal (keeps the component in
  // its parent's React tree so canvas callbacks stay wired) instead of inline.
  portalTarget?: HTMLElement | null;
}

type EmberEditorStateSnapshot = EditorStateSnapshot & {
  yamlEditor: Pick<
    ReturnType<typeof useWorkflowYamlEditorStore.getState>,
    "active" | "draft" | "entrySnapshot" | "stale" | "error"
  >;
};

function captureEmberEditorState(
  captureEditorState: EmberChatProps["captureEditorState"],
): EmberEditorStateSnapshot | null {
  const snapshot = captureEditorState?.();
  if (!snapshot) return null;
  const { active, draft, entrySnapshot, stale, error } =
    useWorkflowYamlEditorStore.getState();
  return {
    ...snapshot,
    yamlEditor: { active, draft, entrySnapshot, stale, error },
  };
}

// Snap-back state keyed by turn_id so rapid resubmits don't clobber a prior
// turn's snapshot before its terminal frame lands. The snapshot captures
// pre-submit canvas state (including unsaved local edits) so Reject / Cancel /
// ERROR can revert exactly what the user submitted.
interface TurnSnapshot {
  snapshot: EmberEditorStateSnapshot | null;
  workflowPersisted?: boolean;
  titlePersisted?: boolean;
  settings: WorkflowSettings | undefined;
  // The canvas as a workflow at submit time. The draft is staged onto the live
  // canvas mid-turn, so Review diffs the proposal against this instead.
  reviewBaseline?: WorkflowApiResponse;
  hadStagedDraft: boolean;
}

// Reject may only undo what the turn did to the canvas. A proposal whose draft
// never reached it leaves it live, and a persisted title survives the restore anyway.
const turnChangedCanvas = (entry: TurnSnapshot): boolean =>
  entry.hadStagedDraft || Boolean(entry.workflowPersisted);

type RecoveryPollOwnership = {
  chatId: string | null;
  turnId: string | null;
  requestId: string;
  reservation?: symbol;
  canonicalRecovery: CanonicalRecovery | null;
  ownsTurn: boolean;
  aliases: string[];
};

type RecoveryPoll = {
  stop: () => void;
  retry?: () => void;
  isReserved?: () => boolean;
  canAdopt?: (chatId: string | null) => boolean;
  retire?: (successor: RecoveryPoll) => RecoveryPollOwnership | undefined;
  // History showed this turn running, so the poll follows it now rather than on its next read.
  follow?: (turn: EmberInFlightTurn) => void;
  adopt?: (
    chatId: string | null,
    turnId: string | null,
    options?: {
      requestId: string;
      reservation?: symbol;
      ownsTurn: boolean;
    },
  ) => boolean;
};

type AcceptGatePresentation =
  | Exclude<GateFailure, { kind: "recover" }>
  | ({ kind: "recover" } & AcceptAttempt);

type CanonicalRecovery = {
  poll?: {
    chatId: string | null;
    turnId: string | null;
    requestId: string;
    deadline: number;
    ownsTurn: boolean;
  };
  resumed?: boolean;
  cancellationRequested?: boolean;
  definitiveRejection?: string;
  retryAccept?: boolean;
  retryAcceptAvailable?: boolean;
  workflowPermanentId: string;
  preservedSettings?: WorkflowSettings;
  baseline?: WorkflowApiResponse;
  awaitingTurnId?: string;
  terminalConfirmed?: boolean;
  chatId?: string | null;
  acceptChatId?: string;
  gateAttempt?: AcceptAttempt;
  unattributedClaim?: boolean;
  savedWorkflow?: WorkflowApiResponse;
  // True only when savedWorkflow is a 200's own body; a canonical read proves no Accept.
  savedFromApply?: boolean;
  savedOwnerTurnId?: string | null;
  // A newer draft the server kept past this commit; reconciling canonical must not clear it.
  keepProposalTurnId?: string;
  // The turn whose proposal this Accept took, kept for a proposal with no token to say it.
  acceptedTurnId?: string | null;
  acceptedOutcomeConfirmed?: boolean;
  acceptAttempt?: Pick<
    EmberProposalMetadata,
    "owner_turn_id" | "revision" | "disposition"
  > | null;

  hadLocalEdits?: boolean;
  hadGraphEdits?: boolean;
  localDraftConflict?: boolean;
  draftChoice?: "keep" | "discard";
  retryApply?: () => Promise<boolean>;
  rollback?: TurnSnapshot;
  restoreRollback?: boolean;
  // An interrupted turn commits canonical only if its process died between commit and reply, so a
  // canonical change is not credited to Ember; the editor loads it either way.
  endedInterrupted?: boolean;
  waitingForUnlock: boolean;
  yaml: { draft: string; entrySnapshot: string } | null;
};

// eslint-disable-next-line react-refresh/only-export-components -- Recovery survives routed editors.
export const canonicalRecoveriesByWorkflow = new Map<
  string,
  CanonicalRecovery
>();

// Keep stream failures across route changes until history shows the saved turn.
const failedStreamTimes = new Map<string, number>();

const AUTO_SEND_TIMEOUT_MS = 5000;

const DEFAULT_WINDOW_WIDTH = 600;
const DEFAULT_WINDOW_HEIGHT = 400;
const MIN_WINDOW_WIDTH = 300;
const MIN_WINDOW_HEIGHT = 300;
const OFFSET = 24;

const calculateDefaultPosition = (
  width: number,
  height: number,
  buttonRef?: React.RefObject<HTMLButtonElement>,
) => {
  // If button ref is available, align left edge of window with left edge of button
  if (buttonRef?.current) {
    const buttonRect = buttonRef.current.getBoundingClientRect();
    return {
      x: buttonRect.left - OFFSET,
      y: window.innerHeight - height - 2 * OFFSET,
    };
  }

  // Fallback to centered position
  return {
    x: window.innerWidth / 2 - width / 2,
    y: window.innerHeight - height - 2 * OFFSET,
  };
};

const constrainPosition = (
  x: number,
  y: number,
  width: number,
  height: number,
) => {
  const maxX = window.innerWidth - width - OFFSET;
  const maxY = window.innerHeight - height - OFFSET;

  return {
    x: Math.min(Math.max(0, x), maxX),
    y: Math.min(Math.max(0, y), maxY),
  };
};

function DemonstrationOfferCard({
  disabled,
  disabledReason,
  onStart,
}: {
  disabled: boolean;
  disabledReason: ReactNode;
  onStart: () => void;
}) {
  const demonstratesComputer = useDemonstratesComputer();
  return (
    <EmberCard>
      <CardHeader
        icon={
          <span
            aria-hidden="true"
            className="h-2.5 w-2.5 rounded-full bg-red-500"
          />
        }
        wrapTitle
        title={demonstrateTaskHint(demonstratesComputer)}
      />
      <CardFooter className="flex items-center">
        <TooltipProvider>
          <ControlTooltip
            content={
              disabled
                ? disabledReason
                : "Skyvern records your clicks, typing, and navigation, then turns them into workflow steps"
            }
            blocked={disabled}
            side="top"
          >
            <Button
              type="button"
              size="sm"
              disabled={disabled}
              onClick={onStart}
            >
              Start demonstration
            </Button>
          </ControlTooltip>
        </TooltipProvider>
      </CardFooter>
    </EmberCard>
  );
}

function applyRunningBrowserSelection(
  selection: EmberRunningBrowserSelection | null | undefined,
) {
  if (!selection) return;
  useStudioBrowserStore
    .getState()
    .setEmberRunningBrowserSessionId(
      selection.state === "selected"
        ? (selection.browser_session_id ?? null)
        : null,
    );
}

export function EmberChat({
  isNewAgent = false,
  organizationId,
  captureProductEvent,
  onWorkflowUpdate,
  captureEditorState,
  restoreEditorState,
  onWorkflowPersisted,
  onReviewWorkflow,
  onBlockSelect,
  isOpen = true,
  onClose,
  onMessageCountChange,
  onTurnActivityChange,
  buttonRef,
  liveBrowserSessionId,
  workflowRunId: workflowRunIdProp,
  requiresLiveBrowser = false,
  isLiveBrowserReady = false,
  browserStartFailure = null,
  initialMessage,
  templateGuidance,
  onTemplateGuidanceShown,
  initialAttachments,
  initialAction,
  onInitialMessageConsumed,
  onRequestOpen,
  onRecordTask,
  canRecordTask = false,
  runOwnsBrowser = false,
  authoringUnavailableReason,
  docked = false,
  chromeless = false,
  portalTarget,
}: EmberChatProps = {}) {
  const workflowPermanentId = useWorkflowPermanentId();
  const {
    triggerCreatedCard: LiveTriggerCreatedCard = TriggerCreatedCard,
    emberSkillSavedCard: SkillSavedCard,
    useEmberSkillPicker: useSkillPicker = noSkillPicker,
    useAuthoringMachine = noAuthoringMachine,
  } = usePageSlots();
  const authoringMachine = useAuthoringMachine(workflowPermanentId);
  const preferredMachineId = authoringMachine?.id ?? null;
  const thisMacId = authoringMachine?.thisMac ? authoringMachine.id : null;
  const demonstratesComputer = useDemonstratesComputer();
  const triggers = useOpenTriggers();
  const hasTriggersPanel = triggers.available;
  const openTriggerInPanel = (eventTriggerId: string) => {
    // The trigger list may be cached from before Ember created this one.
    void queryClient.invalidateQueries({ queryKey: ["eventTriggers"] });
    triggers.open(eventTriggerId);
  };
  const docEditorEnabled = useWorkflowDocEditorFlag();
  const logging = useLogging();
  useLayoutEffect(() => {
    if (workflowPermanentId)
      useWorkflowTitleStore.getState().startEmberMetadata(workflowPermanentId);
  }, [workflowPermanentId]);
  const outstandingAccept = useWorkflowYamlEditorStore((state) =>
    workflowPermanentId ? state.pendingAccepts[workflowPermanentId] : undefined,
  );
  const unattributedClaim =
    (outstandingAccept?.snapshot as CanonicalRecovery | undefined)
      ?.unattributedClaim === true;
  const initialHandoffMessageId = `initial-ember-message-${workflowPermanentId ?? "pending"}`;
  // Set when a file is staged while the composer is hidden or not yet mounted.
  const focusComposerWhenShownRef = useRef(false);
  const [messages, setMessages] = useState<ChatMessage[]>(() => [
    ...(templateGuidance
      ? [
          {
            id: TEMPLATE_GUIDANCE_MESSAGE_ID,
            sender: "ai" as const,
            content: templateGuidance,
            kind: "status_notice" as const,
          },
        ]
      : []),
    ...(templateGuidance !== undefined
      ? [
          {
            id: TEMPLATE_INPUTS_MESSAGE_ID,
            sender: "ai" as const,
            content: "",
            kind: "template_inputs" as const,
          },
        ]
      : []),
    ...(!initialAction && initialMessage
      ? [
          {
            id: initialHandoffMessageId,
            sender: "user" as const,
            content: initialMessage,
            kind: "initial_handoff" as const,
            attachedFiles: initialAttachments,
          },
        ]
      : []),
  ]);
  const messagesRef = useRef(messages);
  messagesRef.current = messages;
  useEffect(() => {
    const ids = messages.flatMap(
      (message) =>
        message.narrative?.createdTriggers.map(
          (trigger) => trigger.eventTriggerId,
        ) ?? [],
    );
    const current = useEmberCreatedTriggersStore.getState().ids;
    if (
      ids.length !== current.length ||
      ids.some((id, index) => id !== current[index])
    )
      useEmberCreatedTriggersStore.setState({ ids });
  }, [messages]);
  useEffect(() => () => useEmberCreatedTriggersStore.setState({ ids: [] }), []);
  const templateGuidanceShownRef = useRef(onTemplateGuidanceShown);
  templateGuidanceShownRef.current = onTemplateGuidanceShown;
  useMountEffect(() => {
    if (templateGuidance !== undefined) templateGuidanceShownRef.current?.();
  });
  const [workPlan, setWorkPlan] = useState<string[]>([]);
  const [proposedWorkflow, setProposedWorkflow] =
    useState<WorkflowApiResponse | null>(null);
  const stagedProposalUsesGmail = useMemo(
    () => proposalUsesGmail(proposedWorkflow),
    [proposedWorkflow],
  );
  const proposalCodeWarnings = useCodeBlockWarnings(
    useMemo(
      () =>
        codeBlockSources(proposedWorkflow?.workflow_definition?.blocks ?? []),
      [proposedWorkflow],
    ),
  );
  const [pendingProposalMetadata, setPendingProposalMetadataState] =
    useState<EmberProposalMetadata | null>(null);
  // Written with the state, not after a commit: an Accept resuming from its await reads it to
  // tell whether the staged proposal is still the one it accepted.
  const stagedProposalMetadata = useRef<EmberProposalMetadata | null>(null);
  const setPendingProposalMetadata = useCallback(
    (metadata: EmberProposalMetadata | null) => {
      stagedProposalMetadata.current = metadata;
      setPendingProposalMetadataState(metadata);
    },
    [],
  );
  const [pendingProposalRun, setPendingProposalRun] =
    useState<EmberProposalRunFacts | null>(null);
  // Owning turn of the current proposedWorkflow. Kept alongside it (never
  // merged into one object) so the gate can re-attach to its owning message.
  const [pendingProposalTurnId, setPendingProposalTurnId] = useState<
    string | null
  >(null);
  // Read inside the long-lived stream handler, where the state value is stale.
  const pendingProposalTurnIdRef = useRef<string | null>(null);
  useEffect(() => {
    pendingProposalTurnIdRef.current = pendingProposalTurnId;
  }, [pendingProposalTurnId]);
  // What the pending gate reports after a failed Accept or proposal reload;
  // its Retry re-runs that call.
  const [gateFailure, setGateFailure] = useState<AcceptGatePresentation | null>(
    null,
  );
  const [isAccepting, setIsAccepting] = useState(false);
  const [startupReadyFor, setStartupReadyFor] = useState<string | null>(null);
  const [startupFailed, setStartupFailed] = useState(false);
  const [startupRetry, setStartupRetry] = useState(0);
  const startupPending = Boolean(
    workflowPermanentId && startupReadyFor !== workflowPermanentId,
  );
  const deferredStartupClaim = useRef<{
    workflowPermanentId: string;
    row: EmberChatHistoryResponse;
  } | null>(null);
  const acceptHoldReason = startupPending
    ? "Checking saved Ember changes. Retry if the check fails."
    : isAccepting
      ? ACCEPT_IN_FLIGHT_SAVE_REASON
      : outstandingAccept
        ? unattributedClaim
          ? WORKFLOW_CLAIMED_SAVE_REASON
          : gateFailure?.kind === "saved"
            ? ACCEPT_SAVED_NOT_SHOWN_SAVE_REASON
            : gateFailure?.kind === "changed"
              ? PROPOSAL_CHANGED_SAVE_REASON
              : ACCEPT_UNCONFIRMED_SAVE_REASON
        : null;
  const reloadCardShowing =
    gateFailure?.kind === "reload" && Boolean(proposedWorkflow);
  const saveHoldReason =
    acceptHoldReason ??
    (reloadCardShowing ? ACCEPT_STALE_CANVAS_SAVE_REASON : null);
  useLayoutEffect(() => {
    if (!saveHoldReason) return;
    const { setSaveBlockedReason } = useWorkflowHasChangesStore.getState();
    setSaveBlockedReason(saveHoldReason);
    return () => setSaveBlockedReason(null);
  }, [saveHoldReason]);
  const acceptUnresolved = acceptHoldReason !== null;
  const restoreAcceptFromHistory = useRef<
    (row: EmberChatHistoryResponse) => void
  >(() => {});
  useEffect(
    () =>
      useWorkflowYamlEditorStore.subscribe(() => {
        const deferred = deferredStartupClaim.current;
        const state = useWorkflowYamlEditorStore.getState();
        if (
          deferred &&
          deferred.workflowPermanentId === workflowPermanentId &&
          (!state.editorOwner ||
            state.editorOwner.workflowPermanentId === workflowPermanentId) &&
          !state.commitInProgress &&
          !state.authoringInProgress &&
          !state.emberAcceptance
        ) {
          deferredStartupClaim.current = null;
          restoreAcceptFromHistory.current(deferred.row);
          if (!deferredStartupClaim.current)
            setStartupReadyFor(workflowPermanentId ?? null);
        }
      }),
    [workflowPermanentId],
  );
  // Bumped by every send, so a plain proposal reload started before a newer turn
  // cannot apply its older row over that turn's proposal.
  const sendEpochRef = useRef(0);
  // Transient ring highlight on the gate the pending-proposal chip just
  // scrolled to; cleared after the flash window.
  const [gateFlashTurnId, setGateFlashTurnId] = useState<string | null>(null);
  // Turn IDs the user explicitly rejected. This is client-local because reject
  // only reverts the local canvas; the backend proposalDisposition stays fixed.
  const [rejectedTurnIds, setRejectedTurnIds] = useState<Set<string>>(
    new Set(),
  );
  // Mirror of rejectedTurnIds for manual Accept, hydrated from the server and
  // updated immediately when this tab receives a successful apply response.
  const [acceptedTurnIds, setAcceptedTurnIds] = useState<Set<string>>(
    new Set(),
  );
  const acceptedTurnIdsRef = useRef<Set<string>>(new Set());
  // Only a narrative row keeps its own resolved card, so a gate rendered anywhere else unmounts
  // with its proposal; this keeps the receipt where that gate was until the chat moves on.
  const [acceptReceiptAnchor, setAcceptReceiptAnchor] = useState<string | null>(
    null,
  );
  const gateReceiptAnchorRef = useRef<string | null>(null);
  const [autoAccept, setAutoAccept] = useState<boolean>(false);
  // Counts the user's own auto-accept writes, so a chat-row read that started before one cannot undo it.
  const autoAcceptWrites = useRef(0);
  // Counts Accept applies that settled, so a recovery-poll or chat-row resync read that started
  // before one cannot restore the proposal, or re-arm the claim, that the apply replaced.
  const acceptApplies = useRef(0);
  // Bumped when a question answer starts sending or a rating is saved; a history read that began before it is
  // stale for cards.
  const answerEpochRef = useRef(0);
  // Accepts still running, per chat. Each apply writes its chat's auto_accept when it lands, so that chat's
  // Turn off must go after it; another chat's Accept cannot write it and must not hold it back.
  const acceptsInFlight = useRef(new Map<string, Promise<void>>());
  // How many Turn offs are in flight per chat. Their review gates offer no Accept until every one finishes, so
  // no Accept can start after a disable and write auto_accept back on. Counted, not a flag: one chat's Turn off
  // must not free another's, and a chip that remounts on a chat switch must not free the request still running.
  const [turningOffCounts, setTurningOffCounts] = useState<
    ReadonlyMap<string, number>
  >(() => new Map());
  const noteAutoAcceptWrite = () => {
    autoAcceptWrites.current += 1;
  };
  const setAutoAcceptFromWrite = (value: boolean) => {
    noteAutoAcceptWrite();
    setAutoAccept(value);
  };
  const [inputValue, setInputValue] = useState("");
  const [pickedSkill, setPickedSkill] = useState<string | null>(null);
  // An agent's own skill may not exist for the next agent, so a pick never carries over.
  const [pickedFor, setPickedFor] = useState(workflowPermanentId);
  if (pickedFor !== workflowPermanentId) {
    setPickedFor(workflowPermanentId);
    setPickedSkill(null);
  }
  const pickedSkillRef = useRef<string | null>(null);
  const skillPicker = useSkillPicker({
    workflowPermanentId: workflowPermanentId ?? null,
    inputValue,
    onPick: (name) => {
      setPickedSkill(name);
      setInputValue("");
    },
  });
  // A pick the user can no longer see (the flag or their role changed) is not sent.
  const composerSkill = skillPicker.available ? pickedSkill : null;
  pickedSkillRef.current = composerSkill;
  const composerSkillTokenRef = useRef<HTMLButtonElement>(null);
  const [composerSkillIndent, setComposerSkillIndent] = useState(0);
  const lastDictatedTextRef = useRef("");
  const takenNoteTextRef = useRef<string | null>(null);
  const addDemonstrationNoteRef = useRef<() => Promise<void>>(async () => {});
  // The prompt being written when a question arrived. It waits here while the composer answers
  // the question, so neither text can land in the other's place.
  const [promptHeldForQuestion, setPromptHeldForQuestion] = useState("");
  const answeringQuestionRef = useRef(false);
  const [attachments, setAttachments] = useState<EmberAttachedFile[]>([]);
  // A file returned to the tray after a failed send may already be saved on that message, so
  // removing its chip must not delete it; only a never-posted upload is safe to delete.
  const postedFileIds = useRef<Set<string>>(new Set());
  // Files whose chat request is on the wire but not yet confirmed; a same-tick duplicate can hold the
  // same ids, so nothing reached through that duplicate may delete them until the request settles.
  const inFlightFileIds = useRef<Set<string>>(new Set());
  // Files whose page-exit delete was issued and has not been answered yet, plus whether the page is
  // currently hidden: an upload that lands while hidden has no chip anyone can act on.
  const reclaimingFiles = useRef<Map<string, EmberAttachedFile>>(new Map());
  const pageHiddenRef = useRef(false);
  const attachmentsRef = useRef<EmberAttachedFile[]>([]);
  attachmentsRef.current = attachments;
  // Files a send has taken out of the tray but not yet posted; only unmount cleanup can reach them.
  // One entry per send that has taken files out of the tray and not yet posted them. New chat can
  // abort a send mid-preflight and let the next one start, so several can be waiting at once.
  const unpostedSendsRef = useRef<Set<EmberAttachedFile[]>>(new Set());
  const composerMountedRef = useRef(true);
  const returnFilesToTray = useCallback((files: EmberAttachedFile[]) => {
    // A file whose page-exit delete is on the wire, or already done, must not come back: its chip
    // could never be removed again, since the second delete answers 404.
    const restorable = files.filter(
      (item) => !reclaimingFiles.current.has(item.file_id),
    );
    if (restorable.length === 0) return;
    setAttachments((current) => {
      const known = new Set(current.map((item) => item.file_id));
      return [
        ...current,
        ...restorable.filter((item) => !known.has(item.file_id)),
      ];
    });
  }, []);
  const [pendingAttachments, setPendingAttachments] = useState<
    PendingAttachment[]
  >([]);
  const pendingAttachmentsRef = useRef<PendingAttachment[]>([]);
  pendingAttachmentsRef.current = pendingAttachments;
  const attachmentInputRef = useRef<HTMLInputElement>(null);
  const fileDragDepthRef = useRef(0);
  const [isFileDragging, setIsFileDragging] = useState(false);
  const [isLoading, setIsLoading] = useState(false);
  // A stop is a round trip to the backend; without this the control stays
  // live-looking and users press it repeatedly.
  const [isStopping, setIsStopping] = useState(false);
  // Rendered under the followed turn's steps: a message would land above steps that keep arriving.
  const [followedStopNotice, setFollowedStopNotice] = useState<{
    turnId: string;
    content: string;
  } | null>(null);
  const [stopArmed, setStopArmed] = useState(false);
  useTurnActivityChange(isLoading, onTurnActivityChange);
  const setEmberTurnActive = useStudioBrowserStore((s) => s.setEmberTurnActive);
  useTurnActivityChange(
    docked && isLoading,
    docked ? setEmberTurnActive : undefined,
  );
  const [queuedPrompt, setQueuedPrompt] = useState<QueuedPrompt | null>(null);
  const [narrative, setNarrative] =
    useState<TurnNarrativeState>(EMPTY_NARRATIVE);
  // mirror of the latest narrative state so async SSE handlers
  // closed over `handleSend`'s scope can read the live value instead of the
  // stale closure capture from submit time.
  const narrativeRef = useRef<TurnNarrativeState>(EMPTY_NARRATIVE);
  useEffect(() => {
    narrativeRef.current = narrative;
  }, [narrative]);
  const applyStoredNarrativeEvent = useCallback(
    (event: NarrativeEvent, base?: TurnNarrativeState) => {
      const next = applyNarrativeEvent(base ?? narrativeRef.current, event);
      narrativeRef.current = next;
      setNarrative(next);
      return next;
    },
    [],
  );
  const { isLoadingHistory, beginHistoryLoad, endHistoryLoad } =
    useHistoryLoad();
  // Active mid-build credential pause frame for the in-flight turn. Cleared at
  // turn_start and at every terminal so a dead resume_token can never render.
  const [livePauseFrame, setLivePauseFrame] =
    useState<EmberCredentialRequiredUpdate | null>(null);
  // Every card the live turn raised; only one is open at a time, so the earlier ones render as receipts.
  const [livePauseFrameHistory, setLivePauseFrameHistory] = useState<
    EmberCredentialRequiredUpdate[]
  >([]);
  const [recoveredPauseFrames, setRecoveredPauseFrames] = useState<
    EmberCredentialRequiredUpdate[]
  >([]);
  // Local credential-card resolutions keyed by turn_id: live pauses after a
  // successful resume POST, and terminal-mode connect/skip (which never POST).
  // name is captured at connect so the receipt keeps showing it after the turn
  // goes terminal and the live frame (and its matching list) is gone.
  const [credentialResolutions, setCredentialResolutions] = useState<
    Record<string, CredentialResolution>
  >({});
  // Live pause answers keyed by resume_token: one turn can raise a pick card and then an update card.
  const [pauseCardResolutions, setPauseCardResolutions] = useState<
    Record<string, CredentialResolution>
  >({});
  const pauseCardResolutionsRef = useRef(pauseCardResolutions);
  pauseCardResolutionsRef.current = pauseCardResolutions;
  const [lateSavedLogins, setLateSavedLogins] = useState<LateSavedLogins>({});
  // Per resume token: the site question a pick raised, and whether its answer is still being saved.
  const [siteQuestions, setSiteQuestions] = useState<
    Record<string, { question: CredentialSiteQuestion; pending: boolean }>
  >({});
  // Per resume token: the user set aside the question the card opened with, to pick another login.
  const [dismissedFrameQuestions, setDismissedFrameQuestions] = useState<
    Record<string, true>
  >({});
  // Per resume token: a Done in flight, the site a Done found no sign-in for, or a Done that failed to save.
  const [manualSignIns, setManualSignIns] = useState<
    Record<
      string,
      { busy: boolean; notFoundHost?: string; saveFailed?: boolean }
    >
  >({});
  // Status only, per card; the code itself is never kept here.
  const [oneTimeCodes, setOneTimeCodes] = useState<
    Record<string, Omit<OneTimeCodeOffer, "onSubmit">>
  >({});
  // Terminal asks whose auto-continue send failed: the optimistic "connected"
  // receipt is rolled back and the ask is forced actionable again (it is no
  // longer the tail) so the user can re-pick instead of hitting a dead end.
  const [strandedTerminalContinuations, setStrandedTerminalContinuations] =
    useState<ReadonlySet<string>>(() => new Set());
  const [credentialModalOpen, setCredentialModalOpen] = useState(false);
  // Bumped when a credential is created so the card's picker re-fetches and includes the new one.
  const [credentialsReloadKey, setCredentialsReloadKey] = useState(0);
  // Routes the add-credential modal's onCredentialCreated back to the card that
  // opened it: a live frame (POST resume) or a terminal turn (local resolve).
  // isLastMessage is captured at open time so a terminal connect only
  // auto-continues from the conversation's tail, not a scrolled-back card.
  const pendingCredentialConnect = useRef<{
    frame: EmberCredentialRequiredUpdate | null;
    turnId: string;
    isLastMessage: boolean;
    editingCredential?: CredentialApiResponse;
  } | null>(null);
  const pendingDemonstrationCredentialConnect = useRef(false);
  // Original ask turnId whose auto-continue send is in flight, so a stream
  // failure can roll its optimistic resolution back. Cleared in handleSend's
  // finally; only one continuation is ever pending (sends are serialized).
  const pendingTerminalContinuation = useRef<string | null>(null);
  // Latest handleSend for callbacks defined before it (the terminal
  // auto-continue fires from the modal's onCredentialCreated).
  const handleSendRef = useRef<
    | ((messageOverride?: string, options?: SendOptions) => Promise<boolean>)
    | null
  >(null);
  // Single-flight guard for the resume POST against a double-click.
  const credentialResponseInFlight = useRef(false);
  const stopCount = useRef(0);
  const stoppedTurnIds = useRef(new Set<string>());
  const streamingAbortController = useRef<AbortController | null>(null);
  // Synchronous in-flight gate. State (isLoading) lags a render behind, so a
  // rapid double-submit would run a stale closure and start a second stream;
  // this ref is set before the first await and read at the top of handleSend.
  const inFlightRef = useRef(false);
  // Counts sends rather than tracking one in progress: a send that both starts
  // and finishes inside a recovery read leaves inFlightRef false at either end
  // of it, and applying history fetched before that send would drop its turn.
  const sendEpoch = useRef(0);
  // This latch closes the same-render double-click window before React can
  // publish isLoading. Once a selection queues behind another turn, isLoading
  // keeps every account row disabled until that queue drains.
  const connectedAccountChoiceLatch = useRef<string | null>(null);
  const [
    connectedAccountChoicePendingTurnId,
    setConnectedAccountChoicePendingTurnId,
  ] = useState<string | null>(null);
  const [cardAccounts, setCardAccounts] = useState<
    Readonly<Record<string, ConnectedAccountChoice>>
  >({});
  const rememberCardAccount = useCallback(
    (choice: ConnectedAccountChoice) =>
      setCardAccounts((known) => {
        const prior = known[choice.connection_id];
        return prior?.name === choice.name &&
          prior.email_address === choice.email_address
          ? known
          : { ...known, [choice.connection_id]: choice };
      }),
    [],
  );
  // Synchronous mirror of queuedPrompt (like inFlightRef) so a same-tick double
  // submit can't queue twice and orphan the first message. Set via updateQueuedPrompt.
  const queuedPromptRef = useRef<QueuedPrompt | null>(null);
  // Composer text a send just took. A second Enter from a stale closure (same tick, or while
  // dictation finalizes) still reads it, and would queue or append it a second time. Held while
  // the composer stays empty, since only a stale closure can offer that text then.
  const consumedComposerTextRef = useRef<string | null>(null);
  useEffect(() => {
    if (inputValue !== "") consumedComposerTextRef.current = null;
  }, [inputValue]);
  // What the turn was asked to do. completedNormally starts false and is set
  // only on a clean terminal, so every other exit drains the queue as before.
  const lastTurnRef = useRef<{
    content: string;
    workflowPermanentId: string | undefined;
    hadAudio: boolean;
    hadBlockTarget: boolean;
    browserSessionId: string | null;
    attachmentIds: string[];
    skillName: string | null;
    completedNormally: boolean;
  } | null>(null);
  const pendingMessageId = useRef<string | null>(null);
  const pendingCancelToken = useRef<string | null>(null);
  const pendingSteersRef = useRef<PendingSteer[]>([]);
  // The running turn's chat, which a brand-new chat learns from turn_start rather than at the end.
  const turnChatIdRef = useRef<string | null>(null);
  const [pendingSteers, setPendingSteers] = useState<PendingSteer[]>([]);
  // Removes and returns the matching steers, so whichever of delivery, refusal or the turn's end
  // reaches a steer first is the only one that acts on it.
  const takePendingSteers = useCallback(
    (match: (steer: PendingSteer) => boolean) => {
      const taken = pendingSteersRef.current.filter(match);
      if (taken.length > 0) {
        pendingSteersRef.current = pendingSteersRef.current.filter(
          (steer) => !match(steer),
        );
        setPendingSteers(pendingSteersRef.current);
      }
      return taken;
    },
    [],
  );

  const requeueSteersRef = useRef<(steers: PendingSteer[]) => void>(() => {});
  const followedTurnRef = useRef<FollowedTurn | null>(null);
  const [followedTurn, setFollowedTurnState] = useState<FollowedTurn | null>(
    null,
  );
  const setFollowedTurn = useCallback((next: FollowedTurn | null) => {
    const current = followedTurnRef.current;
    if (
      current === next ||
      (current &&
        next &&
        current.turnId === next.turnId &&
        current.chatId === next.chatId &&
        current.cancelToken === next.cancelToken)
    )
      return;
    followedTurnRef.current = next;
    setFollowedTurnState(next);
  }, []);
  // Read by cancelSend, which must not re-create on every render of the arming signal.
  const turnObservablyRunningRef = useRef(false);
  const stopArmTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const armStop = useCallback(() => {
    if (stopArmTimer.current !== null) {
      clearTimeout(stopArmTimer.current);
      stopArmTimer.current = null;
    }
    setStopArmed(true);
  }, []);
  const cancelSafetyTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const gateFlashTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  // Backend cancel watcher polls Redis: a turn can complete normally between
  // the cancel POST and the watcher firing, so the frontend must remember it.
  const cancelInFlightController = useRef<AbortController | null>(null);
  const recoveryPolls = useRef(new Map<string, RecoveryPoll>());
  const chatPresentationGeneration = useRef(0);
  const recoverySnapshotStamps = useRef(new Map<string, number>());
  const recoveryGeneration = useRef(0);
  const recoveryCancelTokens = useRef(new Map<string, string>());
  const rememberRecoveryCancelTokens = useCallback(
    (data: EmberChatHistoryResponse) => {
      if (
        data.request_turn_id &&
        "request_cancel_token" in data &&
        typeof data.request_cancel_token === "string"
      )
        recoveryCancelTokens.current.set(
          data.request_turn_id,
          data.request_cancel_token,
        );
      for (const message of data.chat_history) {
        const outcome = message.turn_outcome;
        if (
          outcome?.copilot_turn_id &&
          "request_cancel_token" in outcome &&
          typeof outcome.request_cancel_token === "string"
        ) {
          recoveryCancelTokens.current.set(
            outcome.copilot_turn_id,
            outcome.request_cancel_token,
          );
        }
      }
      for (const question of data.question_interactions ?? []) {
        if (question.status === "pending" && data.pending_question_cancel_token)
          recoveryCancelTokens.current.set(
            question.turn_id,
            data.pending_question_cancel_token,
          );
      }
    },
    [],
  );
  const emberReservation = useRef<symbol | null>(null);
  const turnOwner = useRef<{
    reservation: symbol;
    generation: number;
    editor: ReturnType<
      typeof useWorkflowYamlEditorStore.getState
    >["editorOwner"];
  } | null>(null);
  const isEmberOwnerCurrent = useCallback((reservation: symbol) => {
    const owner = turnOwner.current;
    const state = useWorkflowYamlEditorStore.getState();
    return Boolean(
      composerMountedRef.current &&
      owner?.reservation === reservation &&
      owner.generation === recoveryGeneration.current &&
      owner.editor === state.editorOwner &&
      (!owner.editor || owner.editor.active),
    );
  }, []);
  const isEmberTurnCurrent = useCallback(
    (reservation: symbol) =>
      isEmberOwnerCurrent(reservation) &&
      useWorkflowYamlEditorStore.getState().emberAcceptance === reservation,
    [isEmberOwnerCurrent],
  );
  const editorSnapshotCaptureRef = useRef(captureEditorState);
  useLayoutEffect(() => {
    editorSnapshotCaptureRef.current = captureEditorState;
  }, [captureEditorState]);
  const reserveEmberTurn = useCallback(
    (action?: "send" | "accept") => {
      const editor = useWorkflowYamlEditorStore.getState().editorOwner;
      if (
        !composerMountedRef.current ||
        (editor &&
          (!editor.active ||
            editor.workflowPermanentId !== workflowPermanentId))
      )
        return null;
      if (action) {
        useWorkflowYamlEditorStore.getState().flushDraft?.();
        flushBufferedEditorEdits();
      }
      const snapshot =
        action === "send"
          ? captureEmberEditorState(editorSnapshotCaptureRef.current)
          : null;
      const reservation = beginEmberAcceptance();
      if (!reservation) return null;
      if (action === "send") pendingSubmitSnapshot.current = snapshot;
      emberReservation.current = reservation;
      turnOwner.current = {
        reservation,
        generation: recoveryGeneration.current,
        editor,
      };
      return reservation;
    },
    [workflowPermanentId],
  );
  const pendingCanonicalRecovery = useRef<CanonicalRecovery | null>(null);
  const captureLiveTurnRecovery = useRef<
    (() => CanonicalRecovery | null) | null
  >(null);
  const canonicalRecoveryInFlight = useRef(false);
  const canonicalRecoveryAbort = useRef<AbortController | null>(null);
  const [recoveryControls, setRecoveryControls] = useState<{
    retry: () => void;
    reject: () => void;
    reload?: () => void;
    cancelling?: boolean;
    conflict?: { keep: () => void; discard: () => void };
  } | null>(null);
  // A turn resumed from saved human input has no live SSE controller, but it
  // still owns the composer until history proves that continuation finished.
  const recoveredTurnOwnerRef = useRef<string | null>(null);
  // The poll is declared before the reconcile it calls on a recovered row.
  const reconcileCanonicalWorkflowRef = useRef<
    | ((
        reservation?: symbol,
        signal?: AbortSignal,
      ) => Promise<boolean | undefined>)
    | null
  >(null);
  const applyInFlightDraftRef = useRef<
    | ((
        draft: WorkflowApiResponse,
        turnId: string,
        reservation: symbol | undefined,
        recovery: CanonicalRecovery | null,
      ) => boolean)
    | null
  >(null);
  const deferredInFlightTurn = useRef<{
    chatId: string;
    turn: EmberInFlightTurn;
  } | null>(null);
  const [emberChatId, setEmberChatId] = useState<string | null>(null);
  const [questionInteractions, setQuestionInteractions] = useState<
    QuestionInteraction[]
  >([]);
  const [questionCancelToken, setQuestionCancelToken] = useState<string | null>(
    null,
  );
  // Mirrors emberChatId for async handlers that would otherwise
  // close over a stale value across renders (e.g. clearProposedWorkflow).
  const emberChatIdRef = useRef<string | null>(null);
  const logEmberRequestFailure = useCallback(
    (
      operation: EmberFailureOperation,
      error: unknown,
      chatId = emberChatIdRef.current,
    ) => {
      const fields = getEmberFailureLogFields(error);
      const log =
        typeof fields.http_status === "number" &&
        fields.http_status >= 400 &&
        fields.http_status < 500
          ? logging.warn
          : logging.error;
      log("Ember request failed", {
        operation,
        workflow_permanent_id: workflowPermanentId,
        chat_id: chatId,
        ...fields,
      });
    },
    [logging, workflowPermanentId],
  );
  const captureEmberEvent = useCallback(
    (event: string, properties: Record<string, unknown>) => {
      captureProductEvent?.(event, {
        org_id: organizationId,
        workflow_permanent_id: workflowPermanentId,
        ...properties,
      });
    },
    [captureProductEvent, organizationId, workflowPermanentId],
  );
  const nextStepTurn = useNextStepTurn({
    messages,
    acceptedTurnIds,
    chatId: emberChatId,
    workflowPermanentId,
  });
  const [nextStepShownTurnId, setNextStepShownTurnId] = useState<string | null>(
    null,
  );
  // A new applyHistoryResponse restarts the startup history load, so it reads this function from a ref.
  const captureEmberEventRef = useRef(captureEmberEvent);
  captureEmberEventRef.current = captureEmberEvent;
  const turnSnapshots = useRef<Map<string, TurnSnapshot>>(new Map());
  // Snapshot captured at submit time. Moved into turnSnapshots once
  // turn_start lands and we know the BE-assigned turn_id.
  const pendingSubmitSnapshot = useRef<EmberEditorStateSnapshot | null>(null);
  const pendingSubmitSettings = useRef<WorkflowSettings | undefined>();
  const proposalPreservedSettings = useRef<{
    workflow: WorkflowApiResponse;
    settings: WorkflowSettings | undefined;
  } | null>(null);
  // Most recent turn_id observed via turn_start; used by Reject and by
  // legacy error frames that don't carry a turn_id.
  const latestTurnId = useRef<string | null>(null);
  // Active recorded-action timeline polls keyed by workflow_run_id, and the
  // ids whose poll already converged on a terminal verdict. Together they stop
  // a run from being polled twice and from restarting after it finalized.
  const actionPollRef = useRef<Map<string, number>>(new Map());
  const finalizedActionRunIds = useRef<Set<string>>(new Set());
  // Runs whose last applied timeline read showed every agent step finished;
  // only these may skip the read when a step card mounts.
  const agentStepsReadFinished = useRef<Set<string>>(new Set());
  // Per-run timeline request numbers: interval fetches can resolve out of
  // order, and only a response newer than the last applied one may land.
  const actionFetchSeq = useRef<
    Map<string, { issued: number; settled: number; applied: number }>
  >(new Map());
  // Run ids the Ember claimed via run_outcome — the turn narrates these
  // itself, so useRunLifecycleAnnouncements suppresses their lifecycle lines by
  // identity (an unrelated run seen in the same window must still be narrated).
  const turnOwnedRunIds = useRef<Set<string>>(new Set());
  const rememberTurnOwnedRun = useCallback((runId: string) => {
    const owned = turnOwnedRunIds.current;
    owned.add(runId);
    while (owned.size > MAX_TURN_SNAPSHOTS) {
      const oldest = owned.values().next().value;
      if (oldest === undefined) break;
      owned.delete(oldest);
    }
  }, []);
  const [watchedTurnRuns, setWatchedTurnRuns] = useState<WatchedTurnRun[]>([]);
  const pendingTurnRunIds = useRef(new Set<string>());
  const watchTurnRuns = useCallback(
    (runs: WatchedTurnRun[], replace: boolean) => {
      setWatchedTurnRuns((prev) => {
        const byId = new Map(
          replace ? [] : prev.map((run) => [run.runId, run] as const),
        );
        for (const run of runs) {
          if (run.restored && byId.has(run.runId)) continue;
          byId.delete(run.runId);
          byId.set(run.runId, run);
        }
        return [...byId.values()].slice(-MAX_TURN_SNAPSHOTS);
      });
    },
    [],
  );
  // The run this turn pointed the studio's Browser pane at; written once per
  // run and kept after it finishes so the pane can show that run's replay.
  const focusedTurnRunId = useRef<string | null>(null);
  // Build-follow: while a docked turn streams, the canvas follows the block the
  // Ember is working on. Any pointer press outside the Ember pane hands
  // control back to the user for the rest of the turn (log-tail semantics).
  const buildFollowEngaged = useRef(false);
  const lastFollowedLabelRef = useRef<string | null>(null);
  // Focusing the turn's run is the Ember acting for the user, not a
  // navigation they asked for, so it must not add a Back step.
  const { openPane, setOpenPanes, resolveLivePanes } = useStudioPanes();
  const { reopenEditor } = useStudioPaneDefaults();
  const switchStudioRun = useSwitchStudioRun({
    replace: true,
    systemFocus: true,
  });
  useEffect(() => {
    emberChatIdRef.current = emberChatId;
  }, [emberChatId]);
  // emberChatIdRef is assigned by the effect above, so it names the OLD chat until a
  // commit after navigation starts. Anything comparing it can therefore pass in that window.
  // This counter moves the instant a user navigates, the way sendEpochRef does for sends, so an
  // in-flight write can tell that the ground moved without waiting for the ref to catch up.
  const chatNavEpochRef = useRef(0);
  // A SEPARATE counter, because this answers a DIFFERENT QUESTION. chatNavEpochRef answers "did
  // we actually navigate", and it moves when a hydration APPLIES a different chat - so a
  // navigation that FAILS correctly leaves it alone and an in-flight Reject still completes.
  // This one answers "is there a newer user selection", which must move the instant the user
  // selects, whether or not that load ever succeeds. One counter cannot answer both: advancing
  // the navigation counter on selection would abandon a Reject over a navigation that never
  // happened.
  const chatSelectionEpochRef = useRef(0);
  const selectedChatIdRef = useRef<string | null>(null);
  // The chat id the last hydration actually applied. Maintained here rather than read back from
  // emberChatIdRef, which lags by a commit - comparing against a lagging value reports
  // a change every time hydration runs twice before the effect catches up.
  const hydratedChatIdRef = useRef<string | null>(null);
  const chatScopeRefs = useMemo<ChatScopeRefs>(
    () => ({
      chatId: emberChatIdRef,
      navEpoch: chatNavEpochRef,
      sendEpoch: sendEpochRef,
    }),
    [],
  );
  useLayoutEffect(() => {
    const activePolls = actionPollRef.current;
    const activeRecoveryPolls = recoveryPolls.current;
    composerMountedRef.current = true;
    setIsLoading(false);
    return () => {
      composerMountedRef.current = false;
      const pending =
        pendingCanonicalRecovery.current ?? captureLiveTurnRecovery.current?.();
      captureLiveTurnRecovery.current = null;
      if (pending && !pending.acceptChatId) {
        canonicalRecoveriesByWorkflow.delete(pending.workflowPermanentId);
        canonicalRecoveriesByWorkflow.set(pending.workflowPermanentId, {
          ...pending,
          retryApply: undefined,
          resumed: true,
        });
        void queryClient.invalidateQueries({
          queryKey: ["workflow", pending.workflowPermanentId],
          exact: true,
          refetchType: "none",
        });
        while (canonicalRecoveriesByWorkflow.size > MAX_TURN_SNAPSHOTS) {
          const oldest = canonicalRecoveriesByWorkflow.keys().next().value;
          if (oldest === undefined) break;
          canonicalRecoveriesByWorkflow.delete(oldest);
        }
      }
      turnOwner.current = null;
      streamingAbortController.current?.abort();
      streamingAbortController.current = null;
      inFlightRef.current = false;
      pendingSteersRef.current = [];
      setPendingSteers([]);
      canonicalRecoveryAbort.current?.abort();
      canonicalRecoveryAbort.current = null;
      canonicalRecoveryInFlight.current = false;
      pendingCanonicalRecovery.current = null;
      if (emberReservation.current) {
        if (
          !Object.values(
            useWorkflowYamlEditorStore.getState().pendingAccepts,
          ).some((item) => item.reservation === emberReservation.current)
        )
          finishEmberAcceptance(emberReservation.current);
        emberReservation.current = null;
      }
      activePolls.forEach((timer) => clearInterval(timer));
      activePolls.clear();
      if (cancelSafetyTimer.current !== null) {
        clearTimeout(cancelSafetyTimer.current);
        cancelSafetyTimer.current = null;
      }
      if (stopArmTimer.current !== null) {
        clearTimeout(stopArmTimer.current);
        stopArmTimer.current = null;
      }
      if (gateFlashTimer.current !== null) {
        clearTimeout(gateFlashTimer.current);
        gateFlashTimer.current = null;
      }
      recoveryGeneration.current += 1;
      activeRecoveryPolls.forEach((poll) => poll.stop());
      activeRecoveryPolls.clear();
    };
  }, [workflowPermanentId]);
  const [size, setSize] = useState({
    width: DEFAULT_WINDOW_WIDTH,
    height: DEFAULT_WINDOW_HEIGHT,
  });
  const [position, setPosition] = useState(
    calculateDefaultPosition(
      DEFAULT_WINDOW_WIDTH,
      DEFAULT_WINDOW_HEIGHT,
      buttonRef,
    ),
  );
  const [isDragging, setIsDragging] = useState(false);
  const [dragStart, setDragStart] = useState({ x: 0, y: 0 });
  const [isResizing, setIsResizing] = useState(false);
  const [resizeDirection, setResizeDirection] = useState<
    "n" | "s" | "e" | "w" | "se" | "sw" | "ne" | "nw"
  >("se");
  const [resizeStart, setResizeStart] = useState({
    x: 0,
    y: 0,
    width: 0,
    height: 0,
    posX: 0,
    posY: 0,
  });
  const credentialGetter = useCredentialGetter();
  const { workflowRunId: routeWorkflowRunId } = useParams();
  const navigate = useNavigate();
  const location = useLocation();
  const initialMessageIdentityRef = useRef({
    workflowPermanentId,
    initialMessage,
  });
  useEffect(() => {
    const previousIdentity = initialMessageIdentityRef.current;
    const workflowChanged =
      previousIdentity.workflowPermanentId !== workflowPermanentId;
    const messageChanged = previousIdentity.initialMessage !== initialMessage;
    initialMessageIdentityRef.current = { workflowPermanentId, initialMessage };

    if (
      !initialAction &&
      initialMessage &&
      (workflowChanged || messageChanged)
    ) {
      setMessages((current) => [
        {
          id: initialHandoffMessageId,
          sender: "user",
          content: initialMessage,
          kind: "initial_handoff",
          attachedFiles: initialAttachments,
        },
        ...current.filter((message) => message.kind !== "initial_handoff"),
      ]);
    } else if (workflowChanged) {
      setMessages((current) =>
        current.filter((message) => message.kind !== "initial_handoff"),
      );
    }
  }, [
    initialAction,
    initialAttachments,
    initialHandoffMessageId,
    initialMessage,
    workflowPermanentId,
  ]);
  // The studio focuses a run via ?wr= (not a path param), so the route param is
  // empty there; an explicit prop grounds the chat in that run and wins.
  const workflowRunId = workflowRunIdProp ?? routeWorkflowRunId;
  const announceRunLifecycle = useCallback((message: ChatMessage) => {
    setMessages((prev) =>
      prev.some((existing) => existing.id === message.id)
        ? prev
        : [...prev, message],
    );
  }, []);
  useRunLifecycleAnnouncements({
    workflowRunId: docked ? workflowRunId : undefined,
    // isLoading here, not inFlightRef: this hook needs a value React re-runs
    // its effect on when the turn ends, which a ref can't do. The one-render
    // lag that matters for the double-submit guard above doesn't matter here.
    turnInFlight: isLoading,
    turnOwnedRunIds,
    watchedTurnRuns,
    announce: announceRunLifecycle,
  });
  // Recorded actions stream into the run timeline as the test run executes.
  // Fetch them repeatedly while a run is live (started from the earliest frame
  // that carries the run id: block_progress on a new backend, run_outcome on an
  // old one), so rows resolve during execution instead of only at adjudication.
  // The reducer merges by actionId (idempotent + grow), so re-fetching the same
  // growing set never duplicates rows and the terminal fetch just converges.
  const fetchRecordedActions = useCallback(
    async (runId: string, options?: { revealed?: boolean }) => {
      if (!workflowPermanentId) return;
      const seqs = actionFetchSeq.current;
      const seq = seqs.get(runId) ?? { issued: 0, settled: 0, applied: 0 };
      seqs.set(runId, seq);
      for (const [id, entry] of seqs) {
        if (seqs.size <= MAX_TURN_SNAPSHOTS) break;
        if (id !== runId && entry.issued === entry.settled) seqs.delete(id);
      }
      const requestNumber = ++seq.issued;
      try {
        const client = await getClient(credentialGetter);
        const response = await client.get<WorkflowRunTimelineItem[]>(
          `/workflows/${workflowPermanentId}/runs/${runId}/timeline`,
        );
        if (requestNumber <= seq.applied) return;
        seq.applied = requestNumber;
        const entries = collectTimelineBlockActions(response.data ?? []);
        const steps = entries.filter((entry) => entry.calls);
        const finished = agentStepsReadFinished.current;
        if (steps.some((entry) => !entry.finished)) {
          finished.delete(runId);
        } else if (steps.length > 0) {
          finished.add(runId);
          while (finished.size > MAX_TURN_SNAPSHOTS) {
            const oldest = finished.values().next().value;
            if (oldest === undefined) break;
            finished.delete(oldest);
          }
        }
        // A revealed read restores only agent step calls, so every other card renders as it does on main.
        const revealed = options?.revealed === true;
        const blocks = entries
          .filter(
            (entry) => entry.calls || (!revealed && entry.actions.length > 0),
          )
          .map((entry) => ({
            workflowRunBlockId: entry.workflowRunBlockId,
            // The API returns actions newest-first; replay must run oldest-first.
            actions: revealed
              ? []
              : [...entry.actions].reverse().map(toRecordedActionSummary),
            calls: entry.calls,
          }));
        if (blocks.length === 0) return;
        const event: EmberBlockActionsEvent = {
          type: "client_block_actions",
          blocks,
          receivedAtMs: Date.now(),
        };
        applyStoredNarrativeEvent(event);
        // The fetch can resolve after the terminal response already froze a
        // snapshot into an AI message; patch it in place instead of
        // delaying the terminal render on this network call.
        setMessages((prev) =>
          prev.map((message) => {
            if (!message.narrative) return message;
            const next = applyNarrativeEvent(message.narrative, event);
            return next === message.narrative
              ? message
              : { ...message, narrative: next };
          }),
        );
      } catch (error) {
        // Best-effort enrichment — the card already shows the real run
        // outcome without a recorded-action replay if this fails.
        console.error("Failed to fetch recorded actions:", error);
      } finally {
        seq.settled += 1;
      }
    },
    [applyStoredNarrativeEvent, credentialGetter, workflowPermanentId],
  );
  const loadAgentStepCalls = useCallback(
    (runId: string, cardHasCalls: boolean) => {
      const seq = actionFetchSeq.current.get(runId);
      if (
        actionPollRef.current.has(runId) ||
        (seq !== undefined && seq.issued > seq.settled)
      ) {
        return;
      }
      // A card re-hydrated from history has no calls even when this run was already read in full.
      if (cardHasCalls && agentStepsReadFinished.current.has(runId)) return;
      void fetchRecordedActions(runId, { revealed: true });
    },
    [fetchRecordedActions],
  );
  const finalizeRecordedActionsPoll = useCallback((runId: string) => {
    const timer = actionPollRef.current.get(runId);
    if (timer !== undefined) {
      clearInterval(timer);
      actionPollRef.current.delete(runId);
    }
    const done = finalizedActionRunIds.current;
    done.add(runId);
    while (done.size > MAX_TURN_SNAPSHOTS) {
      const oldest = done.values().next().value;
      if (oldest === undefined) break;
      done.delete(oldest);
    }
  }, []);
  const startRecordedActionsPoll = useCallback(
    (runId: string | null | undefined) => {
      if (!runId || !workflowPermanentId) return;
      if (
        actionPollRef.current.has(runId) ||
        finalizedActionRunIds.current.has(runId)
      ) {
        return;
      }
      const timers = actionPollRef.current;
      while (timers.size >= MAX_TURN_SNAPSHOTS) {
        const oldest = timers.entries().next().value;
        if (oldest === undefined) break;
        clearInterval(oldest[1]);
        timers.delete(oldest[0]);
      }
      void fetchRecordedActions(runId);
      timers.set(
        runId,
        window.setInterval(
          () => void fetchRecordedActions(runId),
          RECORDED_ACTIONS_POLL_INTERVAL_MS,
        ),
      );
    },
    [fetchRecordedActions, workflowPermanentId],
  );
  const stopAllRecordedActionsPolls = useCallback(() => {
    actionPollRef.current.forEach((timer) => clearInterval(timer));
    actionPollRef.current.clear();
  }, []);
  const releasedTurnRunId = useRef<string | null>(null);
  const arrivedTurnRunId = useRef<string | null>(null);
  const pendingReleaseRunId = useRef<string | null>(null);
  const studioRunIdRef = useRef(workflowRunId);
  studioRunIdRef.current = workflowRunId;
  const focusTurnRun = useCallback(
    (runId: string | null | undefined) => {
      if (!docked || !runId) return;
      const browserStore = useStudioBrowserStore.getState();
      if (browserStore.emberTestStart?.workflowRunId === null) {
        browserStore.setEmberTestStart({ workflowRunId: runId });
      }
      if (focusedTurnRunId.current === runId) return;
      focusedTurnRunId.current = runId;
      if (studioRunIdRef.current === runId) arrivedTurnRunId.current = runId;
      switchStudioRun(runId);
    },
    [docked, switchStudioRun],
  );
  // A narrow stage drops Editor for the run's Browser; give it back once the
  // run this turn focused is over, once per run, and only while the studio
  // shows that run. An end that beats the focus navigation waits for it; once
  // the user leaves the run the release is spent, so returning later never
  // reopens Editor.
  const releaseTurnRun = useCallback(
    (runId: string) => {
      if (
        focusedTurnRunId.current !== runId ||
        releasedTurnRunId.current === runId
      )
        return;
      if (studioRunIdRef.current !== runId) {
        pendingReleaseRunId.current = runId;
        return;
      }
      releasedTurnRunId.current = runId;
      reopenEditor();
    },
    [reopenEditor],
  );
  useEffect(() => {
    const focused = focusedTurnRunId.current;
    if (!focused) return;
    if (workflowRunId === focused) {
      arrivedTurnRunId.current = focused;
      if (pendingReleaseRunId.current === focused) releaseTurnRun(focused);
    } else if (arrivedTurnRunId.current === focused) {
      releasedTurnRunId.current = focused;
    }
  }, [workflowRunId, releaseTurnRun]);
  // The polled run status also ends it, for a stream severed before run_outcome.
  const { data: focusedRunData } = useWorkflowRunQuery({
    workflowRunId: docked ? (workflowRunId ?? undefined) : undefined,
  });
  useEffect(() => {
    if (focusedRunData && runIsLogicallyFinal(focusedRunData)) {
      releaseTurnRun(focusedRunData.workflow_run_id);
    }
  }, [focusedRunData, releaseTurnRun]);
  useEffect(() => {
    const onPointerDown = (event: PointerEvent) => {
      if (!buildFollowEngaged.current) return;
      const target = event.target;
      if (
        !(target instanceof Element) ||
        !target.closest(`#${studioPanelId("ember")}`)
      ) {
        buildFollowEngaged.current = false;
      }
    };
    window.addEventListener("pointerdown", onPointerDown, true);
    return () => window.removeEventListener("pointerdown", onPointerDown, true);
  }, []);
  const followBuildLabel = useCallback(
    (label: string | null) => {
      if (!docked || !label) return;
      const handle = useWorkflowBlockSearchStore.getState().handle;
      if (!handle) return;
      // Follow is a courtesy, so every guard errs toward not moving: the user
      // disengaged (touched the studio) or the frame repeats the block already
      // followed. resolveTimelineBlockJumpNodeId
      // adds the editor-open and unique-canvas-match rules.
      if (
        !buildFollowEngaged.current ||
        label === lastFollowedLabelRef.current
      ) {
        return;
      }
      const nodeId = resolveTimelineBlockJumpNodeId({
        editorOpen: resolveLivePanes().includes("editor"),
        targets: handle.getTargets(),
        label,
      });
      if (nodeId === null) return;
      lastFollowedLabelRef.current = label;
      // Mark the selection before it exists: focusBlock selects on the canvas
      // and useSelectedBlockUrlSync mirrors that into ?selected-block=, merging
      // against the live URL — the marker has to already be there, or the run
      // pin reads the follow as a block the user picked.
      navigate(
        {
          pathname: location.pathname,
          search: searchWithSystemBlockFocus(
            liveSearch(location.search),
            label,
          ),
          hash: location.hash,
        },
        // Same preservation useStudioPanes applies: a follow must not drop the
        // studio's location state (the Ember seed message rides in it).
        {
          replace: true,
          state: liveLocationState(location.search, location.state),
        },
      );
      handle.focusBlock(nodeId);
    },
    [
      docked,
      navigate,
      location.pathname,
      location.search,
      location.hash,
      location.state,
      resolveLivePanes,
    ],
  );
  const replaceStudioSearch = useCallback(
    (nextSearch: (search: string) => string) => {
      const search = liveSearch(location.search);
      const next = nextSearch(search);
      if (next === search) return;
      navigate(
        { pathname: location.pathname, search: next, hash: location.hash },
        {
          replace: true,
          state: liveLocationState(location.search, location.state),
        },
      );
    },
    [
      navigate,
      location.pathname,
      location.search,
      location.hash,
      location.state,
    ],
  );
  useEffect(() => () => applyRunningBrowserSelection({ state: "cleared" }), []);
  const focusEmberBrowser = useCallback(
    (browserSessionId: string | null | undefined) => {
      if (!docked) return;
      replaceStudioSearch((search) =>
        searchWithEmberBrowserFocus(search, browserSessionId),
      );
    },
    [docked, replaceStudioSearch],
  );
  const adoptTestBrowser = useCallback(
    async (runId: string) => {
      const store = useStudioBrowserStore.getState();
      store.setAdoptingHandedOffBrowser(true);
      try {
        const run = await fetchWorkflowRunById(
          credentialGetter,
          runId,
          new AbortController().signal,
        );
        if (run.browser_session_id) {
          await adoptHandedOffBrowser(
            queryClient,
            credentialGetter,
            workflowPermanentId,
            run.browser_session_id,
          );
        }
      } catch {
        // The plain adopt at turn end already re-read the row; a failed read here leaves that result in place.
      } finally {
        store.setAdoptingHandedOffBrowser(false);
      }
    },
    [credentialGetter, workflowPermanentId],
  );
  const showEmberTestBrowserStarting = useCallback(() => {
    if (docked) {
      useStudioBrowserStore
        .getState()
        .setEmberTestStart({ workflowRunId: null });
    }
  }, [docked]);
  // The pane ignores a pin outside an active turn, so a pin left in the URL by
  // an earlier turn is dropped before a new one can make it count again.
  const releaseEmberBrowser = useCallback(() => {
    if (docked) replaceStudioSearch(searchWithEmberBrowserReleased);
  }, [docked, replaceStudioSearch]);
  const [initialChatLink] = useState(() => {
    const chatId = docked
      ? new URLSearchParams(liveSearch(location.search)).get(STUDIO_CHAT_PARAM)
      : null;
    return chatId && workflowPermanentId
      ? { workflowPermanentId, chatId }
      : null;
  });
  // Seeds only the first history read of the workflow it arrived with.
  const chatLinkRef = useRef(initialChatLink);
  const [consumedChatLink, setConsumedChatLink] = useState<string | null>(null);
  useEffect(() => {
    if (consumedChatLink === null) return;
    replaceStudioSearch((search) => {
      const params = new URLSearchParams(search);
      if (params.get(STUDIO_CHAT_PARAM) !== consumedChatLink) return search;
      params.delete(STUDIO_CHAT_PARAM);
      return toReadableSearch(params);
    });
    setConsumedChatLink(null);
  }, [consumedChatLink, replaceStudioSearch]);
  const recoverCredentialTurn = useRef<
    (chatId: string, turnId: string) => boolean
  >(() => false);
  const updateRegistration = useCallback(
    (
      frame: EmberCredentialRequiredUpdate,
      update: Partial<
        NonNullable<EmberCredentialRequiredUpdate["registration"]>
      >,
      expiresAt?: string | null,
    ) => {
      // The card's Generate button, its countdown, and a reloaded card all read the frame.
      const apply = (candidate: EmberCredentialRequiredUpdate) =>
        candidate.resume_token === frame.resume_token && candidate.registration
          ? {
              ...candidate,
              registration: { ...candidate.registration, ...update },
              expires_at: expiresAt ?? candidate.expires_at,
            }
          : candidate;
      setLivePauseFrame((prev) => (prev ? apply(prev) : prev));
      setRecoveredPauseFrames((prev) => prev.map(apply));
    },
    [],
  );
  // A Generate whose answer never arrived may still be saving: read the card back until the save settles.
  const refreshRegistrationCard = useCallback(
    async (frame: EmberCredentialRequiredUpdate) => {
      const stopAt = Date.now() + REGISTRATION_SAVE_WINDOW_MS;
      const generation = recoveryGeneration.current;
      const stale = () =>
        recoveryGeneration.current !== generation ||
        (emberChatIdRef.current !== null &&
          emberChatIdRef.current !== emberChatIdOf(frame));
      setCredentialsReloadKey((key) => key + 1);
      try {
        const client = await getClient(credentialGetter, "sans-api-v1");
        for (;;) {
          if (stale()) return;
          const response =
            await readCredentialRecoveryHistory<EmberChatHistoryResponse>(
              client,
              workflowPermanentId,
              {
                params: {
                  ember_chat_id: emberChatIdOf(frame),
                },
              },
            );
          const current = response.data.pending_credential_requests?.find(
            (candidate) => candidate.resume_token === frame.resume_token,
          );
          if (stale() || !current?.registration) return;
          updateRegistration(frame, current.registration, current.expires_at);
          if (current.registration.outcome) {
            setCredentialsReloadKey((key) => key + 1);
            return;
          }
          if (Date.now() >= stopAt) return;
          await new Promise((resolve) =>
            setTimeout(resolve, REGISTRATION_SAVE_POLL_MS),
          );
        }
      } catch (error) {
        console.error(
          "Failed to refresh the credential card:",
          error instanceof Error ? error.message : String(error),
        );
      }
    },
    [credentialGetter, updateRegistration, workflowPermanentId],
  );
  const respondToCredentialPause = useCallback(
    async (
      frame: EmberCredentialRequiredUpdate,
      action:
        | "connected"
        | "skip"
        | "signing_in"
        | "signed_in"
        | "generate"
        | "one_time_code",
      credentialId?: string,
      name?: string,
      siteAnswer?: CredentialSiteAnswer,
      question?: CredentialSiteQuestion,
      onPauseGone?: (status: number | undefined, toComposer: boolean) => void,
      oneTimeCode?: string,
    ): Promise<EmberCredentialResponseResult | undefined> => {
      const generation = recoveryGeneration.current;
      const navEpoch = chatNavEpochRef.current;
      const selectionEpoch = chatSelectionEpochRef.current;
      const stops = stopCount.current;
      // Leaving the frame's chat drops the login; after a Stop of this card's turn or during the POST it
      // goes to the composer, since a queued message would auto-send. A null shown chat is a first turn
      // that has no id yet.
      const fallBackFromEndedPause = (status: number | undefined) => {
        const shownChatId = emberChatIdRef.current ?? turnChatIdRef.current;
        if (
          !onPauseGone ||
          recoveryGeneration.current !== generation ||
          chatNavEpochRef.current !== navEpoch ||
          (chatSelectionEpochRef.current !== selectionEpoch &&
            selectedChatIdRef.current !== emberChatIdOf(frame)) ||
          (shownChatId !== null && shownChatId !== emberChatIdOf(frame))
        )
          return;
        onPauseGone(
          status,
          stopCount.current !== stops ||
            stoppedTurnIds.current.has(frame.turn_id),
        );
      };
      if (credentialResponseInFlight.current) {
        fallBackFromEndedPause(undefined);
        return;
      }
      // A turn this chat saw reply has no pause left, so the post could only be rejected, and
      // reattaching to the turn would hold the message behind the local-edits banner.
      if (
        onPauseGone &&
        !streamingAbortController.current &&
        messagesRef.current.some(
          (message) =>
            message.narrative?.turnId === frame.turn_id &&
            message.narrative.terminal === "response",
        )
      ) {
        fallBackFromEndedPause(404);
        return;
      }
      if (
        !streamingAbortController.current &&
        !recoverCredentialTurn.current(emberChatIdOf(frame), frame.turn_id)
      ) {
        fallBackFromEndedPause(undefined);
        return;
      }
      const reservation = emberReservation.current;
      if (!reservation || !isEmberTurnCurrent(reservation)) {
        fallBackFromEndedPause(undefined);
        return;
      }
      credentialResponseInFlight.current = true;
      const chatId = emberChatIdRef.current;
      try {
        // Ember routes live on base_router (no /api/v1 prefix), like cancel.
        const client = await getClient(credentialGetter, "sans-api-v1");
        if (!isEmberTurnCurrent(reservation)) {
          fallBackFromEndedPause(undefined);
          return;
        }
        const pauseIds = {
          turn_id: frame.turn_id,
          ember_chat_id: emberChatIdOf(frame),
          resume_token: frame.resume_token,
        };
        let generated: EmberCredentialGenerateResult | null = null;
        let result: EmberCredentialResponseResult = {
          result: "accepted",
        };
        if (action === "generate") {
          // The server allows one attempt per card, so Generate goes away as soon as it is sent.
          updateRegistration(frame, { attempted: true });
          generated = (
            await client.post<EmberCredentialGenerateResult>(
              `${EMBER_API_PREFIX}/credential-generate`,
              pauseIds,
            )
          ).data;
          // Any answer, even an unconfirmed one, can mean a new saved login the picker should list.
          setCredentialsReloadKey((key) => key + 1);
        } else {
          if (siteAnswer && question) {
            setSiteQuestions((prev) => ({
              ...prev,
              [frame.resume_token]: { question, pending: true },
            }));
          }
          const response = await client.post<EmberCredentialResponseResult>(
            `${EMBER_API_PREFIX}/credential-response`,
            {
              ...pauseIds,
              action,
              credential_id: action === "connected" ? credentialId : undefined,
              ...(action === "connected" ? { asks_site: true } : {}),
              ...(siteAnswer ? { site_answer: siteAnswer } : {}),
              ...(action === "one_time_code"
                ? { one_time_code: oneTimeCode }
                : {}),
            },
          );
          // A backend that predates sign-in answers 204 with no body.
          if (response.data?.result) result = response.data;
        }
        if (
          !isEmberTurnCurrent(reservation) ||
          recoveryGeneration.current !== generation ||
          emberChatIdRef.current !== chatId ||
          // A new chat's first turn has no chat id client-side until the turn ends.
          (chatId !== null && chatId !== emberChatIdOf(frame))
        ) {
          return;
        }
        if (!streamingAbortController.current) {
          recoverCredentialTurn.current(emberChatIdOf(frame), frame.turn_id);
        }
        if (generated && generated.result !== "connected") {
          updateRegistration(
            frame,
            { outcome: generated.result },
            generated.expires_at,
          );
          // The pause ended before the save landed, so its resume token answers nothing now.
          if (generated.result === "created_not_connected") {
            setPauseCardResolutions((prev) =>
              prev[frame.resume_token]
                ? prev
                : withCappedResolution(prev, frame.resume_token, {
                    outcome: "timeout",
                    name: generated.name ?? undefined,
                  }),
            );
          }
          return result;
        }
        if (
          action === "signing_in" ||
          result.result === "no_sign_in_found" ||
          result.result === "save_failed" ||
          (action === "one_time_code" && result.result !== "code_submitted")
        ) {
          return result;
        }
        const askedSite = result.site_question;
        if (result.result === "site_question" && askedSite) {
          setSiteQuestions((prev) => ({
            ...prev,
            [frame.resume_token]: { question: askedSite, pending: false },
          }));
          return result;
        }
        // The paused turn reads the login back and its credential_pause_resolved frame settles the card.
        if (result.result === "site_change_unknown") return result;
        const siteFacts =
          siteAnswer && question
            ? {
                siteAnswer,
                siteA: question.saved_sites[0],
                savedSites: question.saved_sites,
                siteB: question.site,
                name: question.name,
              }
            : {};
        const resolution: CredentialResolution = generated
          ? {
              outcome: "connected",
              credentialId: generated.credential_id ?? undefined,
              name: generated.name ?? undefined,
            }
          : result.result === "site_changed_not_connected"
            ? {
                outcome: "timeout",
                credentialId,
                ...siteFacts,
                siteSavedNotConnected: true,
              }
            : action === "connected" && siteAnswer === "no"
              ? { outcome: "not_admitted", credentialId, ...siteFacts }
              : action === "connected"
                ? { outcome: "connected", credentialId, name, ...siteFacts }
                : action === "signed_in"
                  ? { outcome: "signed_in" }
                  : action === "one_time_code"
                    ? { outcome: "code_submitted" }
                    : { outcome: "skipped" };
        // The waiter's credential_pause_resolved frame can land first and carries the admitted verdict.
        setPauseCardResolutions((prev) =>
          prev[frame.resume_token]
            ? prev
            : withCappedResolution(prev, frame.resume_token, resolution),
        );
        // An update card fixes the credential the turn already chose, so the turn's answer stays put
        // unless the server records this one as the turn's answer.
        if (answersTurnAsk(frame.reason, resolution.outcome)) {
          setCredentialResolutions((prev) =>
            withCappedResolution(prev, frame.turn_id, resolution),
          );
        }
        return result;
      } catch (error) {
        const endedPauseStatus = onPauseGone
          ? endedCredentialPauseStatus(error)
          : undefined;
        if (endedPauseStatus === undefined && !isEmberTurnCurrent(reservation))
          return;
        // Log only the message: the AxiosError serializes config.data, which
        // carries the one-time resume_token, into the console otherwise.
        console.error(
          "Failed to send credential response:",
          error instanceof Error ? error.message : String(error),
        );
        logEmberRequestFailure("resume_token", error, emberChatIdOf(frame));
        if (endedPauseStatus !== undefined) {
          fallBackFromEndedPause(endedPauseStatus);
          return;
        }
        // Only these answers come before a code is used; after any other, or none, the card cannot say.
        if (
          action === "one_time_code" &&
          ![403, 404, 410, 422, 503].includes(
            (isAxiosError(error) && error.response?.status) || 0,
          )
        ) {
          return { result: "code_unknown" };
        }
        // Generate is never retried: the save may have gone through, so read the card back instead.
        if (action === "generate") {
          void refreshRegistrationCard(frame);
          return;
        }
        if (siteAnswer) {
          // A 409 or 422 saved nothing and reopened the card, so the question is asked again on the next pick.
          const status = isAxiosError(error)
            ? error.response?.status
            : undefined;
          const conflict = status === 409 || status === 422;
          setSiteQuestions((prev) => {
            const next = { ...prev };
            if (conflict) {
              delete next[frame.resume_token];
            } else if (next[frame.resume_token]) {
              next[frame.resume_token] = {
                ...next[frame.resume_token]!,
                pending: false,
              };
            }
            return next;
          });
          if (conflict) {
            setDismissedFrameQuestions((prev) => ({
              ...prev,
              [frame.resume_token]: true,
            }));
          }
          if (status === 422) {
            const detail = isAxiosError(error)
              ? error.response?.data?.detail
              : undefined;
            toast({
              title: "Couldn't save this site on the login",
              description:
                typeof detail === "string" ? detail : "Pick another login.",
              variant: "destructive",
            });
            return;
          }
          if (conflict) {
            toast({
              title: "This login changed",
              description:
                "Its sites changed since the card asked. Pick it again.",
              variant: "destructive",
            });
            return;
          }
        }
        toast({
          title: "Couldn't send your credential response",
          description: "Please try again.",
          variant: "destructive",
        });
      } finally {
        credentialResponseInFlight.current = false;
      }
    },
    [
      credentialGetter,
      isEmberTurnCurrent,
      logEmberRequestFailure,
      refreshRegistrationCard,
      updateRegistration,
    ],
  );
  const checkEmailSetup = useCallback(
    async (
      frame: EmberCredentialRequiredUpdate,
    ): Promise<ManagedAddressSetup> => {
      const client = await getClient(credentialGetter, "sans-api-v1");
      const response = await client.post<EmberCredentialResponseResult>(
        `${EMBER_API_PREFIX}/credential-response`,
        {
          turn_id: frame.turn_id,
          ember_chat_id: emberChatIdOf(frame),
          resume_token: frame.resume_token,
          action: "check_email_setup",
        },
      );
      if (!response.data?.email_setup) {
        throw new Error("The response carried no email setup");
      }
      return response.data.email_setup;
    },
    [credentialGetter],
  );
  const startManualSignIn = useCallback(
    async (frame: EmberCredentialRequiredUpdate) => {
      const result = await respondToCredentialPause(frame, "signing_in");
      if (!result) return;
      // The card's countdown, its place in the open asks, and a reload all read the frame.
      const startSignIn = (candidate: EmberCredentialRequiredUpdate) =>
        candidate.resume_token === frame.resume_token
          ? {
              ...candidate,
              signing_in: true,
              expires_at: result.expires_at ?? candidate.expires_at,
            }
          : candidate;
      setLivePauseFrame((prev) => (prev ? startSignIn(prev) : prev));
      setRecoveredPauseFrames((prev) => prev.map(startSignIn));
    },
    [respondToCredentialPause],
  );
  const finishManualSignIn = useCallback(
    async (frame: EmberCredentialRequiredUpdate) => {
      const token = frame.resume_token;
      setManualSignIns((prev) => ({
        ...prev,
        [token]: { ...prev[token], busy: true },
      }));
      const result = await respondToCredentialPause(frame, "signed_in");
      setManualSignIns((prev) => ({
        ...prev,
        [token]: {
          busy: false,
          notFoundHost:
            result?.result === "no_sign_in_found"
              ? (result.host ?? undefined)
              : undefined,
          saveFailed: result?.result === "save_failed",
        },
      }));
    },
    [respondToCredentialPause],
  );
  const submitOneTimeCode = useCallback(
    async (frame: EmberCredentialRequiredUpdate, code: string) => {
      const token = frame.resume_token;
      setOneTimeCodes((prev) => ({ ...prev, [token]: { busy: true } }));
      const result = await respondToCredentialPause(
        frame,
        "one_time_code",
        undefined,
        undefined,
        undefined,
        undefined,
        undefined,
        code,
      );
      // No result means the code was not used, so the box stays for another try.
      setOneTimeCodes((prev) => ({
        ...prev,
        [token]: {
          busy: false,
          failed:
            !result || result.result === "code_submitted"
              ? undefined
              : result.result === "code_not_accepted"
                ? "not_accepted"
                : result.result === "code_expired"
                  ? "expired"
                  : result.result === "code_unavailable"
                    ? "unavailable"
                    : "unknown",
        },
      }));
    },
    [respondToCredentialPause],
  );
  // Terminal-mode cards have no resume_token — connect/skip is a local UI morph,
  // no network call.
  const resolveTerminalCredential = useCallback(
    (
      turnId: string,
      action: "connected" | "skip",
      credentialId?: string,
      name?: string,
      continued?: boolean,
    ) => {
      setCredentialResolutions((prev) =>
        withCappedResolution(
          prev,
          turnId,
          action === "connected"
            ? { outcome: "connected", credentialId, name, continued }
            : { outcome: "skipped" },
        ),
      );
    },
    [],
  );
  // A terminal ask is a dead-end otherwise: the turn already ended, so connecting
  // a credential does nothing without a fresh turn. Auto-send one — but only from
  // the tail of an idle conversation (SKY-12384 gating), and only when we know
  // the credential's name to reference.
  const continueAfterTerminalConnect = useCallback(
    (
      turnId: string,
      credentialId: string,
      name: string | undefined,
      canContinue: boolean,
    ) => {
      const couldContinue = canContinue && Boolean(name);
      // ONLY the Accept fence. A turn in flight also blocks the continuation, but that case
      // records its receipt deliberately and is covered by its own test; widening this to cover
      // it would change behaviour nobody asked to change.
      const blockedForNow = couldContinue && acceptUnresolved;
      const shouldContinue =
        couldContinue && !isLoading && !isLoadingHistory && !acceptUnresolved;
      if (blockedForNow) {
        // Recording a resolution here would swap the picker for a "Credential added" ✓ on a turn
        // that never continued, and nothing re-attempts once the block lifts. Leaving it
        // unrecorded keeps the card in ask mode so the user can choose again. Note the distinction
        // from `!couldContinue`: there the receipt is correct, because there is nothing to
        // continue and the credential really was added.
        return;
      }
      resolveTerminalCredential(
        turnId,
        "connected",
        credentialId,
        name,
        shouldContinue,
      );
      if (shouldContinue) {
        pendingTerminalContinuation.current = turnId;
        // Re-attempt: drop any prior stranded flag so the receipt shows again.
        setStrandedTerminalContinuations((prev) => {
          if (!prev.has(turnId)) return prev;
          const next = new Set(prev);
          next.delete(turnId);
          return next;
        });
        // Reference the credential by id so Ember can look it up exactly; two saved logins can share a name.
        void handleSendRef.current?.(credentialContinueMessage(credentialId));
      }
    },
    [acceptUnresolved, isLoading, isLoadingHistory, resolveTerminalCredential],
  );
  // Auto-continue send failed: undo the optimistic "connected" resolution and
  // mark the ask stranded so its card renders actionable again for a retry.
  const rollbackPendingTerminalContinuation = useCallback(() => {
    const turnId = pendingTerminalContinuation.current;
    if (turnId === null) return;
    pendingTerminalContinuation.current = null;
    setCredentialResolutions((prev) => {
      if (!(turnId in prev)) return prev;
      const next = { ...prev };
      delete next[turnId];
      return next;
    });
    setStrandedTerminalContinuations((prev) => {
      if (prev.has(turnId)) return prev;
      const next = new Set(prev);
      next.add(turnId);
      return next;
    });
  }, []);
  const openCredentialModal = useCallback(
    (
      frame: EmberCredentialRequiredUpdate | null,
      turnId: string,
      isLastMessage = false,
      editingCredential?: CredentialApiResponse,
    ) => {
      pendingDemonstrationCredentialConnect.current = false;
      pendingCredentialConnect.current = {
        frame,
        turnId,
        isLastMessage,
        editingCredential,
      };
      setCredentialModalOpen(true);
    },
    [],
  );
  const updateQueuedPrompt = useCallback((next: QueuedPrompt | null) => {
    queuedPromptRef.current = next;
    setQueuedPrompt(next);
  }, []);
  // While a question holds the composer, the text waits with the held prompt instead of joining the answer.
  const restoreTextToComposer = useCallback((text: string) => {
    const restore = (current: string) => appendQueuedText(text, current);
    if (answeringQuestionRef.current) setPromptHeldForQuestion(restore);
    else setInputValue(restore);
  }, []);
  const queueCredentialMessage = useCallback(
    (credentialId: string, toComposer: boolean) => {
      const content = credentialContinueMessage(credentialId);
      const queued = queuedPromptRef.current;
      if (!toComposer && queued === null) {
        updateQueuedPrompt({
          id: crypto.randomUUID(),
          origin: "typed",
          content,
          reason: "working",
        });
        return true;
      }
      if (!toComposer && queued?.origin === "typed") {
        updateQueuedPrompt({
          ...queued,
          content: appendQueuedText(queued.content, content),
        });
        return true;
      }
      restoreTextToComposer(content);
      toast({
        title: "Login added to your message",
        description: "Press Send so Ember can use it.",
      });
      return false;
    },
    [restoreTextToComposer, updateQueuedPrompt],
  );
  // A late-saved login's card promises its queued message, so the note goes when the message leaves the queue unsent.
  const forgetLateSavedLogins = useCallback((removedContent: string) => {
    const carried = (credentialId?: string) =>
      credentialId !== undefined &&
      removedContent.includes(credentialContinueMessage(credentialId));
    setLateSavedLogins((prev) =>
      Object.fromEntries(
        Object.entries(prev).filter(
          ([, login]) => !carried(login.credentialId),
        ),
      ),
    );
    setPauseCardResolutions((prev) =>
      Object.fromEntries(
        Object.entries(prev).map(([token, resolution]) => [
          token,
          takesLateSavedLogin(resolution.outcome) &&
          carried(resolution.credentialId)
            ? { ...resolution, credentialId: undefined }
            : resolution,
        ]),
      ),
    );
  }, []);
  const handleCredentialCreated = useCallback(
    (credentialId: string, name?: string) => {
      const ctx = pendingCredentialConnect.current;
      pendingCredentialConnect.current = null;
      setCredentialModalOpen(false);
      // Refresh the picker's cached list so a still-live ask can offer the just-created credential.
      setCredentialsReloadKey((key) => key + 1);
      if (!ctx || ctx.frame?.reason === "credential_email_setup") return;
      if (ctx.frame) {
        const frame = ctx.frame;
        // The pause ended while the form was open, so the login goes to Ember as the next message.
        const sendAsMessage = (
          status: number | undefined,
          toComposer: boolean,
        ) => {
          const answered = pauseCardResolutionsRef.current[frame.resume_token];
          if (answered && !takesLateSavedLogin(answered.outcome)) return;
          // An edited login's message can repeat the turn's opening message, which the queue drops
          // as a duplicate, so it waits in the composer instead.
          const queued = queueCredentialMessage(
            credentialId,
            toComposer || ctx.editingCredential !== undefined,
          );
          // Text in the composer may never be sent, so only a queued message gets the card's note.
          const login = queued ? { credentialId, name } : {};
          // A 409 can also mean the card is mid-answer, so only a 404 or 410 proves it timed out.
          if (answered || status === 404 || status === 410) {
            setPauseCardResolutions((prev) => {
              const ended = prev[frame.resume_token];
              if (ended && !takesLateSavedLogin(ended.outcome)) return prev;
              return withCappedResolution(prev, frame.resume_token, {
                ...(ended ?? { outcome: "timeout" }),
                ...login,
              });
            });
          }
          if (queued)
            setLateSavedLogins((prev) => ({
              ...prev,
              [frame.turn_id]: { credentialId, name },
            }));
        };
        void respondToCredentialPause(
          frame,
          "connected",
          credentialId,
          name,
          undefined,
          undefined,
          sendAsMessage,
        );
      } else {
        continueAfterTerminalConnect(
          ctx.turnId,
          credentialId,
          name,
          ctx.isLastMessage,
        );
      }
    },
    [
      respondToCredentialPause,
      continueAfterTerminalConnect,
      queueCredentialMessage,
    ],
  );
  const textareaRef = useRef<HTMLTextAreaElement | null>(null);
  const composerHintCopyRef = useRef<HTMLSpanElement>(null);
  const { getSaveData } = useWorkflowHasChangesStore();
  const saveDataGetter = useRef(getSaveData);
  saveDataGetter.current = getSaveData;
  const workflowMutationLocked = useWorkflowYamlEditorStore(
    (state) =>
      state.commitInProgress ||
      state.emberAcceptance !== null ||
      state.authoringInProgress,
  );
  const queueDrainLocked = workflowMutationLocked;
  const hasInitializedPosition = useRef(false);
  const hasAutoSentRef = useRef(false);
  const browserFailure = requiresLiveBrowser ? browserStartFailure : null;
  const isWaitingForLiveBrowser = shouldWaitForLiveBrowser({
    requiresLiveBrowser,
    isLiveBrowserReady,
  });
  // Reset on initialMessage/action change so a re-arrival of the prop (without a
  // remount) can fire auto-send again.
  useEffect(() => {
    hasAutoSentRef.current = false;
  }, [initialMessage, initialAction?.nonce]);
  // The server rewrites a typed action's message to its own receipt; echoing that same
  // text keeps the row from changing wording when the persisted history reloads.
  const autoSendMessage = initialAction
    ? diagnoseRunReceipt(initialAction.workflowRunId)
    : initialMessage;
  const onInitialMessageConsumedRef = useRef(onInitialMessageConsumed);
  useEffect(() => {
    onInitialMessageConsumedRef.current = onInitialMessageConsumed;
  }, [onInitialMessageConsumed]);
  // Pinned per workflow so dep-change re-fires can't clobber locally-pushed
  // messages, and so auto-send has a synchronous "history loaded" gate.
  const historyLoadedForRef = useRef<string | null>(null);

  const followSignature = useMemo(
    () =>
      computeFollowSignature(
        messages,
        narrative,
        isLoading,
        isLoadingHistory,
        queuedPrompt,
        Boolean(proposedWorkflow),
        nextStepShownTurnId,
      ),
    [
      messages,
      narrative,
      isLoading,
      isLoadingHistory,
      queuedPrompt,
      proposedWorkflow,
      nextStepShownTurnId,
    ],
  );
  const { scrollRef, isPinned, jumpToLatest, repin } =
    useStickToBottom<HTMLDivElement>(followSignature, {
      enabled:
        isOpen && (!docked || Boolean(portalTarget)) && messages.length > 0,
    });

  const adjustTextareaHeight = useCallback(() => {
    const textarea = textareaRef.current;
    if (!textarea) return;

    // The field is one line high while it measures itself. The chat is taller
    // for that moment, and Safari and Firefox scroll it up.
    const chat = scrollRef.current;
    const chatTop = chat?.scrollTop ?? 0;
    if (composerHintCopyRef.current)
      composerHintCopyRef.current.hidden = Boolean(textarea.value);
    textarea.style.height = "auto";
    if (!textarea.value) {
      textarea.style.overflowY = "hidden";
      return;
    }

    const newHeight = Math.min(textarea.scrollHeight, 150);
    textarea.style.height = `${newHeight}px`;
    textarea.style.overflowY = newHeight >= 150 ? "auto" : "hidden";
    // Setting the same place again would stop a smooth scroll.
    if (chat && chat.scrollTop !== chatTop) chat.scrollTop = chatTop;
  }, [scrollRef]);

  useEffect(() => {
    adjustTextareaHeight();
    // The skill token's indent changes how the text wraps.
  }, [adjustTextareaHeight, inputValue, composerSkillIndent]);

  const resizeObserverRef = useRef<ResizeObserver | null>(null);
  // Bind the observer when the textarea mounts (it can mount late); the width-only guard avoids a resize loop.
  const setTextareaRef = useCallback(
    (node: HTMLTextAreaElement | null) => {
      textareaRef.current = node;
      if (node && focusComposerWhenShownRef.current) {
        focusComposerWhenShownRef.current = false;
        node.focus();
      }
      resizeObserverRef.current?.disconnect();
      resizeObserverRef.current = null;
      adjustTextareaHeight();
      if (!node || typeof ResizeObserver === "undefined") return;
      let lastWidth = node.clientWidth;
      const observer = new ResizeObserver(() => {
        if (node.clientWidth !== lastWidth) {
          lastWidth = node.clientWidth;
          adjustTextareaHeight();
        }
      });
      observer.observe(node);
      resizeObserverRef.current = observer;
    },
    [adjustTextareaHeight],
  );

  const {
    isSupported: isSpeechSupported,
    isListening: isSpeechListening,
    isHearingSpeech: isSpeechHearing,
    stop: stopSpeech,
    cancel: cancelSpeech,
    toggle: toggleSpeech,
    takeAudioBlob: takeSpeechAudioBlob,
    clearTranscript: clearSpeechTranscript,
  } = useSpeechToTextField({
    value: inputValue,
    onChange: (text) => {
      lastDictatedTextRef.current = text;
      setInputValue(text);
    },
    // Dictation follows the textarea: it stays live while a prompt is parked,
    // because that text is now editable and replaceable rather than frozen.
    enabled: isOpen,
  });

  // A queued message's files already left the tray, so throwing the queue away would strand them.
  const discardQueuedPrompt = useCallback(() => {
    const queued = queuedPromptRef.current;
    returnFilesToTray(queued?.attachments ?? []);
    updateQueuedPrompt(null);
    if (queued) forgetLateSavedLogins(queued.content);
  }, [forgetLateSavedLogins, returnFilesToTray, updateQueuedPrompt]);

  const handleNewChat = () => {
    if (acceptUnresolved) return;
    chatNavEpochRef.current += 1;
    setGateFailure(null);
    streamingAbortController.current?.abort();
    streamingAbortController.current = null;
    inFlightRef.current = false;
    pendingSteersRef.current = [];
    setPendingSteers([]);
    setIsLoading(false);
    setRecoveredPauseFrames([]);
    setQuestionInteractions([]);
    setQuestionCancelToken(null);
    resetRecoveryPresentation();
    setMessages([]);
    discardQueuedPrompt();
    applyRunningBrowserSelection({ state: "cleared" });
    setEmberChatId(null);
    emberChatIdRef.current = null;
    setProposedWorkflow(null);
    setPendingProposalMetadata(null);
    setPendingProposalRun(null);
    setPendingProposalTurnId(null);
    setAutoAccept(false);
    setWorkPlan([]);
    setRejectedTurnIds(new Set());
    acceptedTurnIdsRef.current = new Set();
    setAcceptedTurnIds(new Set());
    setAcceptReceiptAnchor(null);
    setNarrative(EMPTY_NARRATIVE);
    turnSnapshots.current.clear();
    setWatchedTurnRuns([]);
    pendingTurnRunIds.current.clear();
    pendingSubmitSnapshot.current = null;
    latestTurnId.current = null;
    connectedAccountChoiceLatch.current = null;
    setConnectedAccountChoicePendingTurnId(null);
    repin();
  };

  const applyHistoryResponse = useCallback(
    (
      data: EmberChatHistoryResponse,
      carryForwardLifecycle = true,
      // Pass for a re-read of the chat on screen; a chat switch or first load always takes the row's value.
      autoAcceptWritesAtRead?: number,
    ) => {
      const sameHydratedChat =
        emberChatIdOf(data) !== null &&
        emberChatIdOf(data) === hydratedChatIdRef.current;
      const nextAcceptedTurnIds = new Set(data.accepted_turn_ids ?? []);
      if (sameHydratedChat) {
        for (const turnId of acceptedTurnIdsRef.current) {
          nextAcceptedTurnIds.add(turnId);
        }
      }
      acceptedTurnIdsRef.current = nextAcceptedTurnIds;
      setAcceptedTurnIds(nextAcceptedTurnIds);
      const {
        proposal: hydratedProposedWorkflow,
        turnId: restoredPendingProposalTurnId,
      } = getPendingProposalFromHistory(data, nextAcceptedTurnIds);
      if (!data.proposed_workflow || hydratedProposedWorkflow) {
        restoreAcceptFromHistory.current(data);
      }
      rememberRecoveryCancelTokens(data);
      setRecoveredPauseFrames(data.pending_credential_requests ?? []);
      setQuestionInteractions(data.question_interactions ?? []);
      setQuestionCancelToken(data.pending_question_cancel_token ?? null);
      applyRunningBrowserSelection(
        [...data.chat_history]
          .reverse()
          .find((message) => message.turn_outcome?.running_browser)
          ?.turn_outcome?.running_browser ?? { state: "cleared" },
      );
      const historyMessages: ChatMessage[] = data.chat_history.map(
        (message, index) => ({
          id: `${index}-${Date.now()}`,
          sender: message.sender,
          content: message.content,
          timestamp: message.created_at,
          messageId: emberChatMessageIdOf(message) ?? undefined,
          feedback: message.feedback ?? null,
          attachedFiles:
            message.attached_files && message.attached_files.length > 0
              ? message.attached_files
              : undefined,
          // The list is stored on the reply's turn; the card belongs under the Done message before it.
          demonstrationItems:
            message.sender === "user"
              ? demonstrationItemsFromPayload(
                  data.chat_history[index + 1]?.narrative_payload,
                )
              : undefined,
          narrative: (() => {
            const hydrated = hydrateHistoryNarrative(
              message.narrative_payload,
              message.turn_outcome,
            );
            if (!hydrated) return undefined;
            // Fall back to the legacy message body when the persisted payload
            // predates terminal-text capture.
            if (!hydrated.terminalMessage && message.content) {
              return {
                ...hydrated,
                terminalMessage: message.content,
                narrativeSummary: hydrated.narrativeSummary ?? message.content,
              };
            }
            return hydrated;
          })(),
        }),
      );
      // A rehydrated turn still owns the run its records name, so the focused-run
      // path stays silent about it; only a run that ends after this load is announced.
      const restoredRuns: WatchedTurnRun[] = [];
      for (const message of historyMessages) {
        const rehydratedRunId = message.narrative?.turnFacts?.runId;
        if (!rehydratedRunId) continue;
        rememberTurnOwnedRun(rehydratedRunId);
        if (message.sender === "ai" && message.timestamp) {
          restoredRuns.push({
            runId: rehydratedRunId,
            ownerCreatedAt: message.timestamp,
            restored: true,
          });
        }
      }
      if (!sameHydratedChat) pendingTurnRunIds.current.clear();
      watchTurnRuns(restoredRuns, !sameHydratedChat);
      latestTurnId.current = restoredPendingProposalTurnId;
      // History never carries run_lifecycle lines (local-only); carry them
      // forward only for the mount-race caller, not an explicit chat switch.
      setMessages((prev) => {
        const initialHandoff = carryForwardLifecycle
          ? prev.find((message) => message.kind === "initial_handoff")
          : undefined;
        const historyIncludesInitialHandoff =
          initialHandoff !== undefined &&
          historyMessages.some(
            (message) =>
              message.sender === "user" &&
              message.content === initialHandoff.content,
          );
        // A reread keeps each row's id and local state. A streamed answer
        // has no message id yet, so its turn names it.
        const priorIds = new Map<string, string>(
          prev.flatMap<[string, string]>((message) => {
            const key =
              (sameHydratedChat && message.messageId) ||
              message.narrative?.turnId;
            return key ? [[key, message.id]] : [];
          }),
        );
        const nextMessages: ChatMessage[] = [
          ...(carryForwardLifecycle
            ? prev.filter(
                (message) =>
                  message.id === TEMPLATE_GUIDANCE_MESSAGE_ID ||
                  message.id === TEMPLATE_INPUTS_MESSAGE_ID,
              )
            : []),
          ...(initialHandoff && !historyIncludesInitialHandoff
            ? [initialHandoff]
            : []),
          ...historyMessages.map((message) => {
            if (!message.messageId) return message;
            const key = [message.messageId, message.narrative?.turnId].find(
              (id) => id && priorIds.has(id),
            );
            const priorId = key && priorIds.get(key);
            if (!key || !priorId) return message;
            priorIds.delete(key);
            return { ...message, id: priorId };
          }),
          ...(carryForwardLifecycle
            ? prev.filter((message) => message.kind === "run_lifecycle")
            : []),
        ];
        return nextMessages;
      });
      // Bumped here rather than when navigation starts, so a history load that FAILS does not
      // strand an in-flight write: the user is still in the old chat, and a completion clearing
      // that chat's state is correct. Synchronous and in the same block as the state write, so
      // it lands a commit before the effect that syncs emberChatIdRef. Compared against
      // what hydration last applied, never against that lagging ref, and only once a chat has
      // been applied - a first hydration is not navigation, and New chat bumps for itself.
      const previouslyHydratedChatId = hydratedChatIdRef.current;
      hydratedChatIdRef.current = emberChatIdOf(data);
      if (
        previouslyHydratedChatId !== null &&
        emberChatIdOf(data) !== previouslyHydratedChatId
      ) {
        chatNavEpochRef.current += 1;
      }
      if (
        workflowPermanentId &&
        !useWorkflowYamlEditorStore.getState().pendingAccepts[
          workflowPermanentId
        ]
      )
        useWorkflowTitleStore
          .getState()
          .trackEmberMetadata(
            workflowPermanentId,
            hydratedProposedWorkflow
              ? `${emberChatIdOf(data)}:${proposalTokenOf(data.proposed_workflow_metadata ?? null) ?? "legacy"}`
              : null,
          );
      setEmberChatId(emberChatIdOf(data));
      if (
        hydratedProposedWorkflow ||
        !pendingCanonicalRecovery.current ||
        pendingCanonicalRecovery.current.chatId !== emberChatIdOf(data)
      ) {
        setProposedWorkflow(hydratedProposedWorkflow);
        setPendingProposalMetadata(
          hydratedProposedWorkflow
            ? (data.proposed_workflow_metadata ?? null)
            : null,
        );
        setPendingProposalRun(
          hydratedProposedWorkflow
            ? (data.proposed_workflow_run ?? null)
            : null,
        );
        setPendingProposalTurnId(
          hydratedProposedWorkflow ? restoredPendingProposalTurnId : null,
        );
      }
      if (
        autoAcceptWritesAtRead === undefined ||
        autoAcceptWritesAtRead === autoAcceptWrites.current
      ) {
        setAutoAccept(data.auto_accept ?? false);
      }
      setWorkPlan(data.work_plan ?? []);
      for (const message of data.chat_history) {
        const outcome = message.turn_outcome;
        if (!outcome?.request_cancel_token) continue;
        const failedAt = failedStreamTimes.get(outcome.request_cancel_token);
        if (failedAt === undefined) continue;
        failedStreamTimes.delete(outcome.request_cancel_token);
        try {
          captureEmberEventRef.current(
            outcome.terminal_reason === INTERRUPTED_TERMINAL_REASON
              ? EMBER_EVENTS.turnInterrupted
              : EMBER_EVENTS.turnRecovered,
            {
              chat_id: emberChatIdOf(data),
              terminal_reason: outcome.terminal_reason ?? null,
              seconds_since_failure: Math.round((Date.now() - failedAt) / 1000),
            },
          );
        } catch {
          // The callers still adopt the recovered turn after this function.
        }
      }
    },
    [
      rememberTurnOwnedRun,
      watchTurnRuns,
      rememberRecoveryCancelTokens,
      setPendingProposalMetadata,
      workflowPermanentId,
    ],
  );

  const stopRecoveryPolls = useCallback(() => {
    // Bumping the generation also discards responses already in flight, which
    // clearTimeout alone cannot cancel.
    recoveryGeneration.current += 1;
    chatPresentationGeneration.current += 1;
    canonicalRecoveryAbort.current?.abort();
    recoveryPolls.current.forEach((poll) => poll.stop());
    recoveryPolls.current.clear();
    if (
      emberReservation.current &&
      !Object.values(useWorkflowYamlEditorStore.getState().pendingAccepts).some(
        (item) => item.reservation === emberReservation.current,
      )
    )
      finishEmberAcceptance(emberReservation.current);
    emberReservation.current = null;
    turnOwner.current = null;
    pendingCanonicalRecovery.current = null;
    setRecoveryControls(null);
    recoverySnapshotStamps.current.clear();
    recoveryCancelTokens.current.clear();
    recoveredTurnOwnerRef.current = null;
    setFollowedTurn(null);
  }, [setFollowedTurn]);

  useEffect(() => {
    const pending = pendingCanonicalRecovery.current;
    if (
      outstandingAccept ||
      pending?.workflowPermanentId !== workflowPermanentId ||
      !pending?.definitiveRejection
    )
      return;
    const description = pending.definitiveRejection;
    stopRecoveryPolls();
    setGateFailure(null);
    setIsAccepting(false);
    toast({ title: "Accept failed", description, variant: "destructive" });
  }, [outstandingAccept, stopRecoveryPolls, workflowPermanentId]);

  const resetRecoveryPresentation = useCallback(() => {
    chatPresentationGeneration.current += 1;
    for (const poll of new Set(recoveryPolls.current.values())) {
      if (!poll.isReserved?.()) poll.stop();
    }
    deferredInFlightTurn.current = null;
    recoveredTurnOwnerRef.current = null;
    setFollowedTurn(null);
  }, [setFollowedTurn]);

  const createCanonicalRecovery = useCallback(
    (
      reservation: symbol,
      options: Partial<CanonicalRecovery> = {},
    ): CanonicalRecovery | null => {
      if (!workflowPermanentId || !isEmberTurnCurrent(reservation)) return null;
      const yaml = useWorkflowYamlEditorStore.getState();
      const saveData = saveDataGetter.current();
      const pending: CanonicalRecovery = {
        workflowPermanentId,
        chatId: emberChatIdRef.current,
        baseline: saveData?.workflow,
        preservedSettings: structuredClone(saveData?.settings),
        waitingForUnlock: false,
        yaml: yaml.active
          ? { draft: yaml.draft, entrySnapshot: yaml.entrySnapshot }
          : null,
        ...options,
      };
      pendingCanonicalRecovery.current = pending;
      return pending;
    },
    [isEmberTurnCurrent, workflowPermanentId],
  );

  const startRecoveryPoll = useCallback(
    (
      chatId: string | null,
      turnId: string | null,
      requestId = turnId ?? crypto.randomUUID(),
      reservation?: symbol,
      ownsTurn = false,
      presentationGeneration = chatPresentationGeneration.current,
    ) => {
      const editor = useWorkflowYamlEditorStore.getState().editorOwner;
      if (
        !workflowPermanentId ||
        !composerMountedRef.current ||
        (editor &&
          (!editor.active ||
            editor.workflowPermanentId !== workflowPermanentId)) ||
        (reservation && !isEmberTurnCurrent(reservation))
      )
        return;
      const existing =
        recoveryPolls.current.get(requestId) ??
        (turnId ? recoveryPolls.current.get(turnId) : undefined) ??
        (ownsTurn
          ? [...new Set(recoveryPolls.current.values())].find((poll) =>
              poll.canAdopt?.(chatId),
            )
          : undefined);
      if (
        existing?.adopt?.(chatId, turnId, {
          requestId,
          reservation,
          ownsTurn,
        })
      ) {
        return existing.adopt;
      }
      const generation = recoveryGeneration.current;
      const isPresented = () =>
        chatPresentationGeneration.current === presentationGeneration ||
        (chatId !== null && emberChatIdRef.current === chatId);
      let canonicalRecovery = reservation
        ? pendingCanonicalRecovery.current
        : null;
      let holdingReservation = reservation !== undefined;
      const isCurrent = () =>
        composerMountedRef.current &&
        recoveryGeneration.current === generation &&
        useWorkflowYamlEditorStore.getState().editorOwner === editor &&
        (!editor || editor.active) &&
        (!holdingReservation ||
          (reservation !== undefined && isEmberTurnCurrent(reservation)));
      const claimRecovery = (terminalConfirmed = false) => {
        if (!isCurrent()) return false;
        reservation ??= reserveEmberTurn() ?? undefined;
        if (!reservation) return false;
        holdingReservation = true;
        canonicalRecovery ??= createCanonicalRecovery(reservation, {
          awaitingTurnId: turnId ?? undefined,
          terminalConfirmed,
          hadLocalEdits:
            useWorkflowHasChangesStore.getState().hasChanges ||
            (useWorkflowYamlEditorStore.getState().active &&
              (useWorkflowYamlEditorStore.getState().stale ||
                useWorkflowYamlEditorStore.getState().draft !==
                  useWorkflowYamlEditorStore.getState().entrySnapshot)),
        });
        return canonicalRecovery !== null;
      };
      if ((ownsTurn || holdingReservation) && !claimRecovery()) return;
      const deadline =
        canonicalRecovery?.poll?.deadline ??
        Date.now() + RECOVERY_POLL_BUDGET_MS;
      if (canonicalRecovery)
        canonicalRecovery.poll = {
          chatId,
          turnId,
          requestId,
          deadline,
          ownsTurn,
        };
      let timer: ReturnType<typeof setTimeout> | null = null;
      let step = 0;
      let appliedContent: string | null = null;
      let toolSideEffectsRefreshed = false;
      // Latching an id below makes later reads consistent, but an id resolved
      // from "the workflow's latest chat" is not proof the chat is this turn's,
      // so what gates the untagged fallback is how the poll started.
      const scopedToKnownChat = chatId !== null;
      let untaggedBaseline: number | null = null;
      let inFlight: AbortController | null = null;
      let deadlineTimer: ReturnType<typeof setTimeout> | null = null;
      let consecutiveFailures = 0;
      let supersedeReadsLeft = RECOVERY_POLL_SUPERSEDE_READS;
      let stopped = false;
      let successor: RecoveryPoll | null = null;
      let retryRequested = false;
      let rejecting = false;
      let deadlineReached = false;
      let followingDraft = false;
      let followedOnce = false;
      let followedCancelToken: string | null = null;
      let awaitingUser = false;
      let appliedDraftAt = Number.NEGATIVE_INFINITY;

      const clearTimer = () => {
        if (timer !== null) {
          clearTimeout(timer);
          timer = null;
        }
        // Without this a hung request outlives the budget and unmount cleanup,
        // which clear only the timer.
        inFlight?.abort();
        inFlight = null;
      };
      // A failed stream cannot prove the server did not commit. Keep the
      // editor reserved until reconciliation succeeds or its owner is disposed.
      function releaseReservation() {
        if (!holdingReservation || !reservation) return;
        holdingReservation = false;
        if (
          !isCurrent() &&
          Object.values(
            useWorkflowYamlEditorStore.getState().pendingAccepts,
          ).some((item) => item.reservation === reservation)
        )
          return;
        if (pendingCanonicalRecovery.current === canonicalRecovery)
          pendingCanonicalRecovery.current = null;
        finishEmberAcceptance(reservation);
        if (emberReservation.current === reservation)
          emberReservation.current = null;
      }
      // A followed turn's live bubble would otherwise sit beside the row that ends it.
      // A steer can be delivered after the last poll, so only the turn's own row says which ones it read.
      function endFollow(row?: EmberChatHistoryMessage) {
        if (turnId === null) return;
        if (followedTurnRef.current?.turnId === turnId) setFollowedTurn(null);
        if (!followedOnce || !isCurrent() || inFlightRef.current) return;
        if (narrativeRef.current.turnId === turnId) {
          narrativeRef.current = EMPTY_NARRATIVE;
          setNarrative(EMPTY_NARRATIVE);
        }
        const delivered = new Set(
          (
            hydrateHistoryNarrative(row?.narrative_payload, row?.turn_outcome)
              ?.steerMessages ?? []
          ).map((steer) => steer.steer_id),
        );
        const undelivered = takePendingSteers(
          (steer) => steer.cancelToken === followedCancelToken,
        ).filter((steer) => !delivered.has(steer.steerId));
        // Queued, a steer would go out as the next turn of whichever chat is now shown.
        if (isPresented()) requeueSteersRef.current(undelivered);
        else if (undelivered.length > 0)
          restoreTextToComposer(
            undelivered.map((steer) => steer.text).join("\n"),
          );
      }
      function finish() {
        if (stopped) return;
        const current = isCurrent();
        if (!successor) endFollow();
        stopped = true;
        releaseReservation();
        clearTimer();
        if (deadlineTimer !== null) {
          clearTimeout(deadlineTimer);
          deadlineTimer = null;
        }
        for (const [key, poll] of recoveryPolls.current) {
          if (poll === operation) recoveryPolls.current.delete(key);
        }
        if (
          canonicalRecovery &&
          !successor &&
          pendingCanonicalRecovery.current === null
        )
          setRecoveryControls(null);
        if (!current) return;
        if (turnId !== null && recoveredTurnOwnerRef.current === turnId) {
          recoveredTurnOwnerRef.current = null;
          setIsLoading(false);
        }
      }

      function followRunningTurn(
        inFlightTurn: EmberInFlightTurn | null | undefined,
      ) {
        const wasFollowingDraft = followingDraft;
        const turnRunning = turnId !== null && inFlightTurn?.turn_id === turnId;
        // A severed stream's poll starts without owning its turn, and history showing the turn running hands it over.
        if (turnRunning && !ownsTurn && claimRecovery()) ownsTurn = true;
        followingDraft = turnRunning && holdingReservation;
        if (followingDraft && !wasFollowingDraft) {
          followedOnce = true;
          setMessages((messages) =>
            messages.filter(
              (message) =>
                message.content !== RECOVERY_IN_PROGRESS_MESSAGE ||
                (message.recoveryTurnId !== turnId &&
                  message.recoveryTurnId !== requestId),
            ),
          );
        }
        // An attach right after a chat switch can run before the chat id is presented.
        if (
          followingDraft &&
          isPresented() &&
          recoveredTurnOwnerRef.current !== turnId
        ) {
          recoveredTurnOwnerRef.current = turnId;
          setIsLoading(true);
        }
        if (followingDraft && turnId !== null && inFlightTurn) {
          // Past the deadline nothing polls, so the turn's controls would never update again.
          if (isPresented() && !deadlineReached) {
            followedCancelToken = inFlightTurn.cancel_token ?? null;
            setFollowedTurn({
              turnId,
              chatId,
              cancelToken: inFlightTurn.cancel_token ?? null,
            });
            if (!inFlightRef.current) {
              const delivered = (inFlightTurn.steer_messages ?? []).filter(
                (steer) => steer.delivered_at !== null,
              );
              const hydrated = hydrateNarrativeFromPayload(
                inFlightTurn.narrative,
              );
              if (hydrated?.turnId === turnId) {
                const next = { ...hydrated, steerMessages: delivered };
                narrativeRef.current = next;
                setNarrative(next);
              }
              const deliveredIds = new Set(
                delivered.map((steer) => steer.steer_id),
              );
              takePendingSteers((steer) => deliveredIds.has(steer.steerId));
            }
          } else if (followedTurnRef.current?.turnId === turnId) {
            setFollowedTurn(null);
          }
        }
      }

      // Ending without the turn's row leaves a notice describing work that has
      // stopped, so it reverts to the plain failure it replaced.
      function giveUp() {
        if (!isCurrent()) {
          finish();
          return;
        }
        finish();
        logEmberRequestFailure(
          "recovery_poll_gave_up",
          new Error("Ember recovery polling gave up"),
          chatId,
        );
        setMessages((prev) =>
          prev.map((message) =>
            (message.recoveryTurnId === turnId ||
              message.recoveryTurnId === requestId) &&
            message.content === RECOVERY_IN_PROGRESS_MESSAGE
              ? { ...message, content: SEND_FAILED_MESSAGE }
              : message,
          ),
        );
      }

      const retry = () => {
        if (stopped || !isCurrent()) return;
        clearTimer();
        if (
          canonicalRecovery?.retryAcceptAvailable &&
          !canonicalRecovery.unattributedClaim
        )
          canonicalRecovery.retryAccept = true;
        if (canonicalRecovery?.savedWorkflow) {
          void tick(true);
          return;
        }
        if (deadlineReached) {
          timer = setTimeout(() => {
            timer = null;
            void tick(true);
          }, 0);
          return;
        }
        retryRequested = true;
        schedule();
      };
      function installRecoveryControls() {
        if (!isCurrent() || !holdingReservation || !canonicalRecovery) return;
        if (deadlineReached) {
          setMessages((messages) =>
            messages.filter(
              (message) =>
                message.content !== RECOVERY_IN_PROGRESS_MESSAGE ||
                (message.recoveryTurnId !== turnId &&
                  message.recoveryTurnId !== requestId),
            ),
          );
        }
        if (
          canonicalRecovery.acceptChatId &&
          canonicalRecovery.gateAttempt &&
          !canonicalRecovery.unattributedClaim
        ) {
          const recovery = canonicalRecovery;
          const gateAttempt = canonicalRecovery.gateAttempt;
          setGateFailure((current) =>
            current?.kind === "changed" && gateAttempt?.wroteNothing
              ? current
              : recovery.savedWorkflow
                ? {
                    kind: "saved",
                    savedWorkflow: recovery.savedWorkflow,
                    ownerTurnId: recovery.savedOwnerTurnId ?? null,
                    ...gateAttempt,
                  }
                : deadlineReached
                  ? { kind: "reload", attempt: gateAttempt }
                  : {
                      kind: "recover",
                      ...gateAttempt,
                    },
          );
        }
        setRecoveryControls({
          retry,
          cancelling: canonicalRecovery.cancellationRequested,
          ...(deadlineReached ? { reload: retry } : {}),
          ...(canonicalRecovery.localDraftConflict
            ? {
                conflict: {
                  keep: () => {
                    if (!isCurrent() || !canonicalRecovery) return;
                    canonicalRecovery.draftChoice = "keep";
                    retry();
                  },
                  discard: () => {
                    if (!isCurrent() || !canonicalRecovery) return;
                    canonicalRecovery.draftChoice = "discard";
                    retry();
                  },
                },
              }
            : {}),
          reject: () => {
            if (stopped || !isCurrent() || rejecting) return;
            if (
              canonicalRecovery?.acceptChatId ||
              (!canonicalRecovery?.awaitingTurnId &&
                canonicalRecovery?.terminalConfirmed)
            ) {
              retry();
              return;
            }
            const cancelToken =
              (turnId ? recoveryCancelTokens.current.get(turnId) : undefined) ??
              (requestId !== turnId ? requestId : undefined);
            if (!cancelToken) {
              toast({
                title: "Could not cancel the Ember turn",
                description:
                  "The saved turn has no cancellation token. Retry to check its status.",
                variant: "destructive",
              });
              retry();
              return;
            }
            rejecting = true;
            canonicalRecovery!.cancellationRequested = true;
            canonicalRecovery!.restoreRollback = true;
            installRecoveryControls();
            void (async () => {
              try {
                const client = await getClient(credentialGetter, "sans-api-v1");
                if (stopped || !isCurrent()) return;
                await client.post(
                  `${EMBER_API_PREFIX}/cancel`,
                  {
                    cancel_token: cancelToken,
                    ember_chat_id: chatId,
                    source: "stop_button",
                  },
                  { timeout: CANONICAL_READ_TIMEOUT_MS },
                );
              } catch (error) {
                if (stopped || !isCurrent()) return;
                console.error("Failed to cancel the recovering Copilot turn:", {
                  status: getErrorStatus(error),
                  requestId,
                });
                logEmberRequestFailure("cancel", error, chatId);
                toast({
                  title: "Could not cancel the Ember turn",
                  description: "Ember will keep checking for saved changes.",
                  variant: "destructive",
                });
              } finally {
                rejecting = false;
                retry();
              }
            })();
          },
        });
      }
      // A read that never returns leaves schedule() unreached, so the budget
      // needs a timer of its own or the deadline can never fire.
      function checkDeadline() {
        if (stopped || deadlineReached) return;
        if (!isCurrent()) {
          finish();
          return;
        }
        if (!holdingReservation) {
          giveUp();
          return;
        }
        deadlineReached = true;
        if (turnId !== null && followedTurnRef.current?.turnId === turnId)
          setFollowedTurn(null);
        clearTimer();
        void tick(true);
      }
      if (!canonicalRecovery?.savedWorkflow)
        deadlineTimer = setTimeout(
          checkDeadline,
          Math.max(0, deadline - Date.now()),
        );

      function schedule() {
        if (deadlineReached) return;
        clearTimer();
        // finish() aborts the in-flight read, which surfaces in tick's catch;
        // without this the rejection would reschedule a stopped poll.
        if (stopped) {
          return;
        }
        if (Date.now() >= deadline) {
          checkDeadline();
          return;
        }
        const delay =
          retryRequested || (canonicalRecovery?.acceptChatId && step === 0)
            ? 0
            : followingDraft && !awaitingUser
              ? IN_FLIGHT_DRAFT_POLL_MS
              : (RECOVERY_POLL_DELAYS_MS[step] ?? RECOVERY_POLL_STEADY_MS);
        retryRequested = false;
        step += 1;
        timer = setTimeout(() => {
          timer = null;
          void tick();
        }, delay);
      }

      async function tick(finalCheck = false) {
        if (!isCurrent()) {
          finish();
          return;
        }
        const sendEpochBeforeRead = sendEpoch.current;
        const autoAcceptWritesBeforeRead = autoAcceptWrites.current;
        const controller = new AbortController();
        inFlight = controller;
        let canonicalReadAttempted = false;
        let historyTimeout: ReturnType<typeof setTimeout> | undefined;
        try {
          if (
            holdingReservation &&
            (!canonicalRecovery?.awaitingTurnId ||
              canonicalRecovery.localDraftConflict) &&
            canonicalRecovery?.terminalConfirmed !== false
          ) {
            canonicalReadAttempted = true;
            await reconcileCanonicalWorkflowRef.current?.(
              reservation,
              controller.signal,
            );
            if (stopped || !isCurrent()) {
              finish();
              return;
            }
            if (inFlight !== controller || controller.signal.aborted) return;
            if (pendingCanonicalRecovery.current !== canonicalRecovery) {
              if (turnId === null) {
                setMessages((prev) =>
                  prev.filter(
                    (message) =>
                      message.recoveryTurnId !== (turnId ?? requestId) ||
                      message.content !== RECOVERY_IN_PROGRESS_MESSAGE,
                  ),
                );
              }
              finish();
              return;
            }
          }
          if (
            (canonicalRecovery?.acceptChatId &&
              canonicalRecovery.terminalConfirmed !== false) ||
            canonicalRecovery?.localDraftConflict
          ) {
            installRecoveryControls();
            schedule();
            return;
          }
          const acceptAppliesBeforeRead = acceptApplies.current;
          const answerEpochBeforeRead = answerEpochRef.current;
          const historyRead = (async () => {
            const client = await getClient(credentialGetter, "sans-api-v1");
            if (stopped || controller.signal.aborted)
              throw new Error("History read cancelled");
            return readCredentialRecoveryHistory<EmberChatHistoryResponse>(
              client,
              workflowPermanentId,
              {
                params: {
                  ...(chatId
                    ? { ember_chat_id: chatId }
                    : { workflow_permanent_id: workflowPermanentId }),
                  ...(holdingReservation && turnId === null
                    ? { request_cancel_token: requestId }
                    : {}),
                  ...(turnId !== null ? { include_live_narrative: true } : {}),
                },
                signal: controller.signal,
              },
            );
          })();
          const response = finalCheck
            ? await Promise.race([
                historyRead,
                new Promise<never>((_, reject) => {
                  const abort = () =>
                    reject(
                      new Error("Final history read cancelled or timed out"),
                    );
                  controller.signal.addEventListener("abort", abort, {
                    once: true,
                  });
                  historyTimeout = setTimeout(
                    () => controller.abort(),
                    CANONICAL_READ_TIMEOUT_MS,
                  );
                }),
              ])
            : await historyRead;
          clearTimeout(historyTimeout);
          if (stopped || inFlight !== controller || controller.signal.aborted)
            return;
          if (
            acceptApplies.current !== acceptAppliesBeforeRead ||
            answerEpochRef.current !== answerEpochBeforeRead
          ) {
            schedule();
            return;
          }
          // Without a chat id the read resolves "the workflow's latest chat",
          // which another tab can move by creating a newer one. Latching the
          // first id keeps every later read on the chat this turn recovered in.
          if (chatId === null && emberChatIdOf(response.data)) {
            chatId = emberChatIdOf(response.data);
          }
          if (stopped || !isCurrent()) {
            finish();
            return;
          }
          if (turnId === null && response.data.request_turn_id) {
            adopt(chatId, response.data.request_turn_id);
          }
          rememberRecoveryCancelTokens(response.data);
          const pendingCredentialRequests =
            response.data.pending_credential_requests ?? [];
          if (isPresented()) {
            setRecoveredPauseFrames(pendingCredentialRequests);
            setQuestionInteractions(response.data.question_interactions ?? []);
            setQuestionCancelToken(
              response.data.pending_question_cancel_token ?? null,
            );
          }
          awaitingUser =
            turnId !== null &&
            (pendingCredentialRequests.some(
              (item) => item.turn_id === turnId,
            ) ||
              Boolean(
                response.data.question_interactions?.some(
                  (item) =>
                    item.turn_id === turnId && item.status === "pending",
                ),
              ));
          // The backend can persist the pause before its SSE frame reaches the
          // browser. Once history proves this poll owns a credential wait, it
          // must block another turn just like a poll armed from the live frame.
          if (!ownsTurn && awaitingUser) {
            if (!claimRecovery()) {
              schedule();
              return;
            }
            ownsTurn = true;
            installRecoveryControls();
            if (isPresented()) {
              recoveredTurnOwnerRef.current = turnId;
              setIsLoading(true);
            }
          }
          const inFlightTurn = response.data.in_flight_turn;
          followRunningTurn(inFlightTurn);
          const draftAt = parseServerStamp(inFlightTurn?.latest_draft_at ?? "");
          if (
            followingDraft &&
            turnId !== null &&
            inFlightTurn?.latest_draft &&
            draftAt > appliedDraftAt &&
            isPresented() &&
            !inFlightRef.current &&
            sendEpoch.current === sendEpochBeforeRead &&
            applyInFlightDraftRef.current?.(
              inFlightTurn.latest_draft,
              turnId,
              reservation,
              canonicalRecovery,
            )
          ) {
            appliedDraftAt = draftAt;
          }
          const pendingQuestion = response.data.question_interactions?.find(
            (item) => item.turn_id === turnId && item.status === "pending",
          );
          if (pendingQuestion) {
            if (isPresented()) {
              setEmberChatId(chatId);
              emberChatIdRef.current = chatId;
              setQuestionInteractions(
                response.data.question_interactions ?? [],
              );
              setQuestionCancelToken(
                response.data.pending_question_cancel_token ?? null,
              );
              if (
                holdingReservation ||
                (turnId !== null &&
                  (inFlightRef.current
                    ? narrativeRef.current.turnId === turnId
                    : recoveredTurnOwnerRef.current === turnId))
              ) {
                setIsLoading(false);
              }
            }
            if (holdingReservation) {
              schedule();
            } else {
              finish();
            }
            return;
          }
          if (untaggedBaseline === null) {
            // Polling by workflow_permanent_id can resolve to another tab's
            // chat, so an untagged row there is not ours to adopt. The last row
            // is excluded so a reply that landed before this first read can
            // still clear the baseline it would otherwise have set.
            untaggedBaseline = !scopedToKnownChat
              ? Number.POSITIVE_INFINITY
              : response.data.chat_history
                  .slice(0, -1)
                  .reduce((newest, message) => {
                    const stamp = parseServerStamp(message.created_at);
                    return stamp > newest ? stamp : newest;
                  }, Number.NEGATIVE_INFINITY);
          }
          const row =
            turnId === null
              ? null
              : findRecoveredRow(
                  response.data.chat_history,
                  turnId,
                  untaggedBaseline,
                );
          if (row) {
            // Applying history while a later turn streams would wipe its
            // optimistic rows, so leave the row for a tick after that send.
            // The epoch covers a send that began and ended within this read,
            // which leaves inFlightRef false at both ends of it.
            if (
              inFlightRef.current ||
              sendEpoch.current !== sendEpochBeforeRead
            ) {
              schedule();
              return;
            }
            const recoveryChatId = emberChatIdOf(response.data) ?? chatId;
            const snapshotStamp = response.data.chat_history.reduce(
              (newest, message) =>
                Math.max(
                  newest,
                  parseServerStamp(message.modified_at ?? message.created_at),
                ),
              Number.NEGATIVE_INFINITY,
            );
            if (recoveryChatId && isPresented()) {
              // Concurrent polls replace the full history. A slower response
              // captured before a newer terminal row must not erase that row.
              const latestAppliedStamp =
                recoverySnapshotStamps.current.get(recoveryChatId) ??
                Number.NEGATIVE_INFINITY;
              if (snapshotStamp < latestAppliedStamp) {
                schedule();
                return;
              }
              recoverySnapshotStamps.current.set(recoveryChatId, snapshotStamp);
            }
            endFollow(row);
            if (isPresented() && row.content !== appliedContent) {
              appliedContent = row.content;
              applyHistoryResponse(
                response.data,
                true,
                autoAcceptWritesBeforeRead,
              );
            }
            // A replaceable interrupted row can be superseded by the still-running finalizer.
            if (!isReplaceableInterruptedRow(row.turn_outcome)) {
              if (!toolSideEffectsRefreshed) {
                toolSideEffectsRefreshed = true;
                void queryClient.invalidateQueries({
                  queryKey: ["workflowSchedules", workflowPermanentId],
                });
                void queryClient.invalidateQueries({
                  queryKey: ["eventTriggers"],
                });
                adoptDebugSession(queryClient, workflowPermanentId);
              }
              if (holdingReservation) {
                const narrative = hydrateHistoryNarrative(
                  row.narrative_payload,
                  row.turn_outcome,
                );
                const rowTurnId = row.turn_outcome?.copilot_turn_id;
                const reason = row.turn_outcome?.terminal_reason;
                if (
                  canonicalRecovery?.awaitingTurnId &&
                  canonicalRecovery.awaitingTurnId === rowTurnId
                ) {
                  canonicalRecovery.terminalConfirmed = true;
                  canonicalRecovery.endedInterrupted =
                    reason === INTERRUPTED_TERMINAL_REASON;
                  // A followed turn ends as a live turn does, so a proposal the server kept for it stays on the canvas.
                  canonicalRecovery.restoreRollback ||=
                    !(
                      followedOnce &&
                      response.data.proposed_workflow_metadata
                        ?.owner_turn_id === turnId
                    ) &&
                    (isCancelledTurn(reason, narrative) ||
                      narrative?.terminal === "error" ||
                      (!!reason &&
                        [
                          "cancelled",
                          "error",
                          "copilot_recoverable_failure",
                          INTERRUPTED_TERMINAL_REASON,
                        ].includes(reason)));
                  canonicalReadAttempted = true;
                  await reconcileCanonicalWorkflowRef.current?.(
                    reservation,
                    controller.signal,
                  );
                  if (
                    stopped ||
                    !isCurrent() ||
                    inFlight !== controller ||
                    controller.signal.aborted
                  )
                    return;
                  if (pendingCanonicalRecovery.current !== canonicalRecovery) {
                    finish();
                    return;
                  }
                }
                installRecoveryControls();
                schedule();
                return;
              }
              if (useWorkflowHasChangesStore.getState().hasChanges) {
                finish();
                return;
              }
              if (claimRecovery(true)) {
                installRecoveryControls();
                await reconcileCanonicalWorkflowRef.current?.(
                  reservation,
                  controller.signal,
                );
                if (stopped || !isCurrent() || controller.signal.aborted)
                  return;
                if (pendingCanonicalRecovery.current !== canonicalRecovery) {
                  finish();
                  return;
                }
              }
              schedule();
              return;
            }
            // A turn cancelled operationally (a worker drain) writes this row
            // and never finishes, so waiting out the budget would have every
            // open chat polling in lockstep through a deploy. The user already
            // has a truthful row; only a few reads are spent on a supersede.
            supersedeReadsLeft -= 1;
            if (supersedeReadsLeft <= 0 && !holdingReservation) {
              giveUp();
              return;
            }
          }
        } catch (error) {
          if (stopped || inFlight !== controller) return;
          console.warn("Copilot recovery poll failed:", error);
          if (!isCurrent()) {
            finish();
            return;
          }
          // The usual cause of a severed stream is the client losing the
          // network, and then every read fails too. Rescheduling through that
          // holds the notice for the whole budget and withholds the error the
          // user used to get at once, so a run of failures ends the poll.
          consecutiveFailures += 1;
          if (
            consecutiveFailures >= RECOVERY_POLL_FAILURE_CEILING &&
            !holdingReservation
          ) {
            giveUp();
            return;
          }
          schedule();
          return;
        } finally {
          clearTimeout(historyTimeout);
          if (
            finalCheck &&
            !stopped &&
            inFlight === controller &&
            isCurrent()
          ) {
            // Even an unavailable history endpoint cannot skip the final canonical read.
            if (holdingReservation && !canonicalReadAttempted) {
              await reconcileCanonicalWorkflowRef.current?.(
                reservation,
                controller.signal.aborted ? undefined : controller.signal,
              );
            }
            if (!stopped && isCurrent() && inFlight === controller) {
              if (pendingCanonicalRecovery.current !== canonicalRecovery)
                finish();
              else installRecoveryControls();
            }
          }
          if (inFlight === controller) {
            inFlight = null;
          }
        }
        consecutiveFailures = 0;
        schedule();
      }

      const adopt: NonNullable<RecoveryPoll["adopt"]> = (
        recoveredChatId,
        recoveredTurnId,
        options,
      ) => {
        if (successor)
          return (
            successor.adopt?.(recoveredChatId, recoveredTurnId, options) ??
            false
          );
        if (
          stopped ||
          !isCurrent() ||
          (options?.reservation && !isEmberTurnCurrent(options.reservation))
        )
          return false;
        const collision = recoveredTurnId
          ? recoveryPolls.current.get(recoveredTurnId)
          : undefined;
        if (collision && collision !== operation) {
          const ownership = collision.retire?.(operation);
          if (ownership) {
            chatId ??= ownership.chatId;
            ownsTurn ||= ownership.ownsTurn;
            if (!holdingReservation && ownership.reservation) {
              reservation = ownership.reservation;
              holdingReservation = true;
              canonicalRecovery = ownership.canonicalRecovery;
              requestId = ownership.requestId;
            }
            for (const alias of ownership.aliases)
              recoveryPolls.current.set(alias, operation);
          }
        }
        chatId = recoveredChatId ?? chatId;
        const waitingForRequestCorrelation =
          holdingReservation &&
          turnId === null &&
          canonicalRecovery?.terminalConfirmed === false &&
          options?.ownsTurn &&
          !options.reservation;
        if (!waitingForRequestCorrelation) turnId = recoveredTurnId ?? turnId;
        if (options) {
          if (!holdingReservation && options.reservation) {
            reservation = options.reservation;
            holdingReservation = true;
            canonicalRecovery = pendingCanonicalRecovery.current;
            requestId = options.requestId;
          }
          if (options.ownsTurn && !claimRecovery()) return false;
          ownsTurn ||= options.ownsTurn;
          recoveryPolls.current.set(options.requestId, operation);
        }
        if ((ownsTurn || holdingReservation) && !claimRecovery()) return false;
        if (canonicalRecovery)
          canonicalRecovery.poll = {
            chatId,
            turnId,
            requestId,
            deadline,
            ownsTurn,
          };
        recoveryPolls.current.set(requestId, operation);
        if (turnId !== null) {
          recoveryPolls.current.set(turnId, operation);
          if (holdingReservation && canonicalRecovery) {
            if (!canonicalRecovery.terminalConfirmed)
              canonicalRecovery.awaitingTurnId = turnId;
            installRecoveryControls();
          }
          if (ownsTurn && isPresented()) {
            recoveredTurnOwnerRef.current = turnId;
            setIsLoading(true);
          }
        }
        // An answer re-adopts the poll that backed off while the turn waited, so return to the draft cadence now.
        if (followingDraft) {
          if (awaitingUser) {
            awaitingUser = false;
            if (timer !== null) schedule();
          }
        }
        const deferred = deferredInFlightTurn.current;
        if (
          deferred &&
          holdingReservation &&
          (recoveryPolls.current.get(deferred.turn.turn_id) === operation ||
            (deferred.turn.cancel_token != null &&
              recoveryPolls.current.get(deferred.turn.cancel_token) ===
                operation))
        ) {
          deferredInFlightTurn.current = null;
          queueMicrotask(() => {
            if (inFlightRef.current) return;
            if (
              adopt(deferred.chatId, deferred.turn.turn_id, {
                requestId: deferred.turn.cancel_token ?? deferred.turn.turn_id,
                ownsTurn: true,
              })
            )
              operation.follow?.(deferred.turn);
          });
        }
        return true;
      };
      const operation: RecoveryPoll = {
        stop: finish,
        retry,
        adopt,
        follow: (turn) => {
          if (successor) {
            successor.follow?.(turn);
            return;
          }
          if (stopped || !isCurrent()) return;
          followRunningTurn(turn);
        },
        isReserved: () => holdingReservation,
        canAdopt: (recoveredChatId) =>
          isCurrent() &&
          holdingReservation &&
          turnId === null &&
          chatId !== null &&
          chatId === recoveredChatId,
        retire: (replacement) => {
          if (stopped || !isCurrent()) return;
          const ownership: RecoveryPollOwnership = {
            chatId,
            turnId,
            requestId,
            reservation: holdingReservation ? reservation : undefined,
            canonicalRecovery,
            ownsTurn,
            aliases: [...recoveryPolls.current].flatMap(([alias, poll]) =>
              poll === operation ? [alias] : [],
            ),
          };
          // Ownership moves before cleanup so retirement cannot unlock the editor.
          holdingReservation = false;
          successor = replacement;
          finish();
          return ownership;
        },
      };
      adopt(chatId, turnId);
      installRecoveryControls();
      if (!canonicalRecovery?.savedWorkflow) schedule();
      return adopt;
    },
    [
      applyHistoryResponse,
      credentialGetter,
      workflowPermanentId,
      rememberRecoveryCancelTokens,
      createCanonicalRecovery,
      isEmberTurnCurrent,
      logEmberRequestFailure,
      reserveEmberTurn,
      restoreTextToComposer,
      setFollowedTurn,
      takePendingSteers,
    ],
  );

  restoreAcceptFromHistory.current = (row) => {
    const rowChatId = emberChatIdOf(row);
    if (!workflowPermanentId || !rowChatId) return;
    const remaining = row.proposed_claim_expires_in_seconds;
    const metadata = row.proposed_workflow_metadata;
    // A tokenless marker is recoverable only when history positively records its turn as accepted.
    const stored = readStoredAccept(workflowPermanentId);
    const sameChatStored = stored?.chatId === rowChatId ? stored : null;
    const storedTurnId = sameChatStored?.acceptAttempt?.owner_turn_id;
    const storedTurnAccepted =
      storedTurnId != null && row.accepted_turn_ids?.includes(storedTurnId);
    const storedReceiptMatchesProposal =
      storedTurnAccepted &&
      (!row.proposed_workflow || metadata?.owner_turn_id === storedTurnId);
    const ownStored =
      sameChatStored !== null &&
      metadata != null &&
      sameChatStored.acceptAttempt?.owner_turn_id === metadata.owner_turn_id &&
      sameChatStored.acceptAttempt?.revision === metadata.revision
        ? sameChatStored
        : null;
    if (
      !(typeof remaining === "number" && remaining > 0) &&
      metadata?.disposition !== "accepting" &&
      !ownStored &&
      !storedReceiptMatchesProposal
    )
      return;
    const parked =
      useWorkflowYamlEditorStore.getState().pendingAccepts[workflowPermanentId];
    if (parked) return;
    const reservation = emberReservation.current ?? reserveEmberTurn();
    if (!reservation || !isEmberTurnCurrent(reservation)) {
      deferredStartupClaim.current = { workflowPermanentId, row };
      setStartupReadyFor(null);
      return;
    }
    const existing = pendingCanonicalRecovery.current;
    const snapshot: EmberAcceptSnapshot & CanonicalRecovery = {
      ...existing,
      workflowPermanentId,
      chatId: rowChatId,
      acceptChatId: rowChatId,
      acceptAttempt: ownStored?.acceptAttempt ?? metadata ?? null,
      acceptedTurnId:
        existing?.acceptedTurnId ??
        sameChatStored?.acceptAttempt?.owner_turn_id ??
        null,
      // History reports a live claim from any chat on the workflow, and a proposal can stay
      // accepting after its own claim died, so only this tab's stored Accept makes the claim its own.
      unattributedClaim: !ownStored,
      gateAttempt: {
        alwaysAccept: ownStored?.alwaysAccept ?? row.auto_accept ?? false,
        token: proposalTokenOf(metadata ?? null),
        wroteNothing: false,
      },
      baseline: existing?.baseline ?? getSaveData()?.workflow,
      preservedSettings:
        existing?.preservedSettings ?? structuredClone(getSaveData()?.settings),
      hadLocalEdits:
        existing?.hadLocalEdits ??
        useWorkflowHasChangesStore.getState().hasChanges,
      terminalConfirmed: existing?.terminalConfirmed ?? true,
      waitingForUnlock: existing?.waitingForUnlock ?? false,
      yaml: existing?.yaml ?? null,
    };
    // The stored marker claims the Accept as this tab's own. A foreign claim is read again
    // from history after a reload.
    if (!snapshot.unattributedClaim)
      storePendingAccept(workflowPermanentId, {
        chatId: snapshot.chatId,
        acceptAttempt: snapshot.acceptAttempt,
        alwaysAccept: snapshot.gateAttempt?.alwaysAccept ?? false,
      });
    const recovery = existing
      ? (Object.assign(existing, snapshot) as typeof snapshot)
      : snapshot;
    pendingCanonicalRecovery.current = recovery;
    useWorkflowYamlEditorStore.setState((state) => ({
      pendingAccepts: {
        ...state.pendingAccepts,
        [workflowPermanentId]: { reservation, snapshot: recovery },
      },
    }));
    if (
      ![...recoveryPolls.current.values()].some((poll) => poll.isReserved?.())
    )
      startRecoveryPoll(snapshot.chatId, null, undefined, reservation);
  };

  const attachInFlightTurn = useCallback(
    (chatId: string, turn: EmberInFlightTurn) => {
      deferredInFlightTurn.current = null;
      if (inFlightRef.current) return;
      const turnPoll =
        recoveryPolls.current.get(turn.turn_id) ??
        (turn.cancel_token
          ? recoveryPolls.current.get(turn.cancel_token)
          : undefined);
      // The lock may be held by this same turn's poll, which adopts the turn instead of waiting on itself.
      if (
        !turnPoll?.isReserved?.() &&
        editorBusyForEmberLock(useWorkflowYamlEditorStore.getState())
      ) {
        deferredInFlightTurn.current = { chatId, turn };
        return;
      }
      if (
        startRecoveryPoll(
          chatId,
          turn.turn_id,
          turn.cancel_token ?? undefined,
          undefined,
          true,
        )
      )
        recoveryPolls.current.get(turn.turn_id)?.follow?.(turn);
    },
    [startRecoveryPoll],
  );

  useEffect(
    () =>
      useWorkflowYamlEditorStore.subscribe((state) => {
        const deferred = deferredInFlightTurn.current;
        if (!deferred || editorBusyForEmberLock(state)) return;
        deferredInFlightTurn.current = null;
        if (emberChatIdRef.current !== deferred.chatId) return;
        queueMicrotask(() =>
          attachInFlightTurn(deferred.chatId, deferred.turn),
        );
      }),
    [attachInFlightTurn],
  );

  const adoptRecoveredTurns = useCallback(
    (data: EmberChatHistoryResponse, hadCredentialRecoveryToken: boolean) => {
      const chatId = emberChatIdOf(data);
      const pendingRequests = data.pending_credential_requests ?? [];
      let pending: { turn_id: string } | undefined =
        pendingRequests[pendingRequests.length - 1] ??
        data.question_interactions?.find((item) => item.status === "pending");
      const completedTurnIds = new Set(
        data.chat_history.flatMap((message) =>
          message.sender === "ai" &&
          message.turn_outcome?.copilot_turn_id &&
          !isReplaceableInterruptedRow(message.turn_outcome)
            ? [message.turn_outcome.copilot_turn_id]
            : [],
        ),
      );
      if (!pending && data.in_flight_turn && chatId) {
        attachInFlightTurn(chatId, data.in_flight_turn);
        return;
      }
      if (!pending && chatId && !hadCredentialRecoveryToken) {
        const unanswered = [...data.chat_history]
          .reverse()
          .find(
            (message) =>
              message.sender === "user" &&
              message.turn_id &&
              !completedTurnIds.has(message.turn_id),
          );
        if (unanswered?.turn_id && !data.proposed_workflow) {
          pending = { turn_id: unanswered.turn_id };
          toast({
            title: "Could not recover the Ember turn controls",
            description:
              "The saved turn has no cancellation token. Retry to check its status.",
            variant: "destructive",
          });
        }
      }
      if (pending) {
        const adopted = startRecoveryPoll(
          chatId,
          pending.turn_id,
          undefined,
          undefined,
          true,
          chatPresentationGeneration.current,
        );
        if (adopted && data.in_flight_turn?.turn_id === pending.turn_id)
          recoveryPolls.current
            .get(pending.turn_id)
            ?.follow?.(data.in_flight_turn);
        if (
          adopted &&
          data.question_interactions?.some(
            (item) =>
              item.turn_id === pending.turn_id && item.status === "pending",
          )
        )
          setIsLoading(false);
      }
    },
    [attachInFlightTurn, startRecoveryPoll],
  );

  const loadChatInPlace = useCallback(
    async (chatId: string, selected = false, idleRefresh = false) => {
      if (pendingCanonicalRecovery.current?.acceptChatId) return;
      if (!workflowPermanentId) return;
      const isChatSwitch = emberChatIdRef.current !== chatId;
      if (isChatSwitch) {
        streamingAbortController.current?.abort();
        streamingAbortController.current = null;
        inFlightRef.current = false;
        setIsLoading(false);
      }
      resetRecoveryPresentation();
      const loadSeq = idleRefresh ? null : beginHistoryLoad();
      discardQueuedPrompt();
      if (!idleRefresh) {
        setRejectedTurnIds(new Set());
        setAcceptReceiptAnchor(null);
      }
      if (isChatSwitch) {
        acceptedTurnIdsRef.current = new Set();
        setAcceptedTurnIds(new Set());
      }
      setNarrative(EMPTY_NARRATIVE);
      if (!idleRefresh) {
        // Reject reads these to restore the canvas, so a refresh of the same chat keeps them.
        turnSnapshots.current.clear();
        pendingSubmitSnapshot.current = null;
        latestTurnId.current = null;
        repin();
      }
      // This function is the one the identity guards exist to defend against, and it did not
      // guard itself: its response was applied unconditionally, so a user who hit New chat while
      // it was loading got the abandoned chat written back over them. Captured before the fetch
      // and checked before the apply - the apply is what moves this counter, so a legitimate
      // load still passes its own check.
      const navEpochAtStart = chatNavEpochRef.current;
      const selectionAtStart = chatSelectionEpochRef.current;
      const sendEpochAtStart = sendEpoch.current;
      const autoAcceptWritesAtRead = autoAcceptWrites.current;
      const acceptAppliesAtRead = acceptApplies.current;
      const answerEpochAtRead = answerEpochRef.current;
      try {
        const client = await getClient(credentialGetter, "sans-api-v1");
        const response =
          await readCredentialRecoveryHistory<EmberChatHistoryResponse>(
            client,
            workflowPermanentId,
            {
              params: {
                workflow_permanent_id: workflowPermanentId,
                ember_chat_id: chatId,
                include_live_narrative: true,
              },
            },
          );
        if (
          chatNavEpochRef.current !== navEpochAtStart ||
          chatSelectionEpochRef.current !== selectionAtStart ||
          (idleRefresh &&
            (sendEpoch.current !== sendEpochAtStart ||
              acceptApplies.current !== acceptAppliesAtRead))
        ) {
          return;
        }
        // A rating or an answer sent meanwhile made this read too old to apply.
        if (idleRefresh && answerEpochRef.current !== answerEpochAtRead) {
          return "outdated";
        }
        // Hydration bumps only when it replaces a chat that had an id, so a chat getting its first
        // id is not navigation. A user's selection always is, even from a chat with no id.
        if (selected) chatNavEpochRef.current += 1;
        // The old chat may have been scrolled while this one loaded.
        if (selected) repin();
        applyHistoryResponse(
          response.data,
          !isChatSwitch,
          idleRefresh ? autoAcceptWritesAtRead : undefined,
        );
        adoptRecoveredTurns(response.data, response.hadCredentialRecoveryToken);
        // Mark history loaded for this workflow so the mount effect won't reload
        // the latest chat over the one the user just selected.
        historyLoadedForRef.current = workflowPermanentId;
      } catch (error) {
        console.error("Failed to load chat:", error);
        logEmberRequestFailure("chat_load", error, chatId);
        if (!idleRefresh) {
          toast({ title: "Failed to load chat", variant: "destructive" });
        }
      } finally {
        if (loadSeq !== null) endHistoryLoad(loadSeq);
      }
    },
    [
      credentialGetter,
      workflowPermanentId,
      applyHistoryResponse,
      adoptRecoveredTurns,
      resetRecoveryPresentation,
      repin,
      discardQueuedPrompt,
      beginHistoryLoad,
      endHistoryLoad,
      logEmberRequestFailure,
    ],
  );

  // A turn the server opens writes rows while no stream is open, so an idle chat rereads them when shown again.
  const idleRefreshInFlight = useRef(false);
  const refreshIdleChat = useRef(() => {});
  useEffect(() => {
    const refresh = () => {
      const chatId = emberChatIdRef.current;
      if (
        document.visibilityState !== "visible" ||
        !chatId ||
        idleRefreshInFlight.current ||
        inFlightRef.current ||
        isLoading ||
        recoveryPolls.current.size > 0 ||
        queuedPromptRef.current !== null ||
        acceptUnresolved
      )
        return;
      idleRefreshInFlight.current = true;
      void loadChatInPlace(chatId, false, true)
        .finally(() => {
          idleRefreshInFlight.current = false;
        })
        .then((read) => {
          if (read === "outdated") refreshIdleChat.current();
        });
    };
    refreshIdleChat.current = refresh;
    window.addEventListener("focus", refresh);
    document.addEventListener("visibilitychange", refresh);
    // A focused chat gets no focus event, so it also rereads at the server's check-back sweep pace.
    const poll = window.setInterval(() => {
      if (chatShowsRunGroup(queryClient)) refresh();
    }, CHECK_BACK_REREAD_MS);
    return () => {
      refreshIdleChat.current = () => {};
      window.removeEventListener("focus", refresh);
      document.removeEventListener("visibilitychange", refresh);
      window.clearInterval(poll);
    };
  }, [loadChatInPlace, isLoading, acceptUnresolved]);

  recoverCredentialTurn.current = (chatId, turnId) =>
    Boolean(startRecoveryPoll(chatId, turnId, undefined, undefined, true));

  const handleSelectHistoryChat = useCallback(
    (chat: EmberChatSummary) => {
      if (acceptUnresolved) return;
      // ADVANCED BEFORE THE EQUALITY RETURN BELOW, and only here. A user selection must
      // invalidate loads already in flight the moment it is made, including a RE-SELECTION OF
      // THE CHAT ALREADY SHOWN - that is how a user undoes a mis-click, and it takes the early
      // return, so an increment placed after it would never run for exactly that case and a
      // pending load of the other chat would still win.
      //
      // Only USER selections move this. loadChatInPlace has three programmatic callers, and a
      // background reload advancing this counter would cancel a selection the user is waiting
      // on - a worse failure than the one this prevents.
      chatSelectionEpochRef.current += 1;
      selectedChatIdRef.current = emberChatIdOf(chat);
      if (emberChatIdOf(chat) === emberChatIdRef.current) {
        return;
      }
      void loadChatInPlace(emberChatIdOf(chat), true);
    },
    [acceptUnresolved, loadChatInPlace],
  );

  // Hand the studio's Ember pane header its History/New-chat controls.
  // Stable wrappers over refs keep the registration limited to value changes.
  const headerHandlersRef = useRef({ handleSelectHistoryChat, handleNewChat });
  headerHandlersRef.current = { handleSelectHistoryChat, handleNewChat };
  // An Accept cannot be cancelled once sent, so no other chat may take over the
  // gate until it settles (New chat stays usable during a turn only to abort it).
  const headerControlsDisabled =
    isLoading || isLoadingHistory || acceptHoldReason !== null;
  const newChatDisabled = isLoadingHistory || acceptHoldReason !== null;
  useEffect(() => {
    if (!docked) {
      return;
    }
    const store = useEmberHeaderStore.getState();
    store.setControls({
      workflowPermanentId,
      currentChatId: emberChatId,
      onSelectChat: (chat) =>
        headerHandlersRef.current.handleSelectHistoryChat(chat),
      onNewChat: () => headerHandlersRef.current.handleNewChat(),
      disabled: headerControlsDisabled,
      newChatDisabled,
      navigationLockedReason: acceptHoldReason,
    });
    return () => store.setControls(null);
  }, [
    docked,
    workflowPermanentId,
    emberChatId,
    headerControlsDisabled,
    newChatDisabled,
    acceptHoldReason,
  ]);

  const applyWorkflowUpdate = useCallback(
    (
      workflow: WorkflowApiResponse,
      options?: WorkflowUpdateOptions,
      reservation?: symbol,
      preservedSettings = options?.settings,
      discardDraft = false,
    ): boolean => {
      if (reservation && !isEmberTurnCurrent(reservation)) return false;
      try {
        return withEmberAcceptance(reservation, () => {
          if (!onWorkflowUpdate) return;
          const restored = preservedSettings
            ? restoreEmberSettings(
                workflow,
                preservedSettings,
                options?.settings,
              )
            : null;
          const authoredMetadata =
            !discardDraft && options?.persisted
              ? useWorkflowTitleStore.getState().emberMetadataEdits[
                  workflow.workflow_permanent_id
                ]?.edits
              : undefined;
          onWorkflowUpdate(
            workflow,
            restored ? { ...options, settings: restored.settings } : options,
          );
          const title = authoredMetadata?.title ?? workflow.title;
          if (!discardDraft && options?.persisted && typeof title === "string")
            useWorkflowTitleStore.getState().setTitle(title, {
              source: "workflow",
            });
          if (authoredMetadata?.description !== undefined)
            useWorkflowTitleStore
              .getState()
              .setDescriptionFromWorkflow(authoredMetadata.description);
          if (discardDraft) {
            const titleStore = useWorkflowTitleStore.getState();
            titleStore.clearEmberMetadata(workflow.workflow_permanent_id);
            titleStore.trackEmberMetadata(
              workflow.workflow_permanent_id,
              titleStore.emberMetadataEdits[workflow.workflow_permanent_id]
                ?.proposal,
            );
            titleStore.setTitle(workflow.title, { source: "workflow" });
            const yaml = useWorkflowYamlEditorStore.getState();
            if (yaml.active)
              useWorkflowYamlEditorStore.setState({
                draft: yaml.entrySnapshot,
                stale: false,
                error: null,
              });
          }
          if (options?.applied && !options.keepLocalGraph) {
            reconcileYamlDraftAfterGraphChange(() => {
              const definition = convert(workflow).workflow_definition;
              return toBackendYaml(
                buildWorkflowYamlDocument({
                  workflow,
                  settings:
                    restored?.settings ??
                    options?.settings ??
                    apiWorkflowToSettings(workflow),
                  title:
                    useWorkflowTitleStore.getState().title || workflow.title,
                  description:
                    authoredMetadata?.description !== undefined
                      ? authoredMetadata.description
                      : workflow.description,
                  parameters: definition.parameters,
                  blocks: definition.blocks,
                  definitionVersion: definition.version ?? 1,
                }),
              );
            });
          }
          if (
            authoredMetadata?.title !== undefined ||
            authoredMetadata?.description !== undefined ||
            (restored?.settingsChanged && options?.persisted) ||
            useWorkflowYamlEditorStore.getState().stale
          ) {
            useWorkflowHasChangesStore.getState().setHasChanges(true);
            useWorkflowSnapshotStore.getState().markUserEdit();
          }
        });
      } catch (updateError) {
        // No toast here: the one implementation of onWorkflowUpdate (the studio's, in
        // editor/Workspace.tsx) shows "Update failed" itself and then re-throws so this
        // boolean is honest. Toasting again would stack two failure toasts on one event.
        console.error("Failed to update workflow:", updateError);
        logEmberRequestFailure("workflow_update", updateError);
        return false;
      }
    },
    [onWorkflowUpdate, isEmberTurnCurrent, logEmberRequestFailure],
  );

  const restoreTurnSnapshot = useCallback(
    (entry: TurnSnapshot, reservation?: symbol): RestoreResult => {
      if (reservation && !isEmberTurnCurrent(reservation))
        return "refused-locked";
      if (!entry.snapshot) return "restored";
      const outcome: { result: RestoreResult } = { result: "refused-locked" };
      const allowed = withEmberAcceptance(reservation, () => {
        let snapshot = entry.snapshot!;
        if (entry.titlePersisted && !entry.workflowPersisted) {
          const title = useWorkflowTitleStore.getState();
          // The independently saved title survives rollback; its save counter
          // must not make the restored graph dirty.
          snapshot = {
            ...snapshot,
            title: title.title,
            titleHasBeenGenerated: title.titleHasBeenGenerated,
            saveGeneration:
              useWorkflowHasChangesStore.getState().saveGeneration,
          };
        }
        try {
          const { yamlEditor, ...editorSnapshot } = snapshot;
          outcome.result =
            restoreEditorState?.(editorSnapshot) ?? "refused-stale-workflow";
          if (outcome.result === "restored")
            useWorkflowYamlEditorStore.setState(yamlEditor);
        } catch {
          outcome.result = "refused-stale-workflow";
        }
      });
      if (allowed && outcome.result !== "restored")
        toast({
          title: "The draft could not be restored",
          description: "Reload the workflow before continuing.",
          variant: "destructive",
        });
      return allowed ? outcome.result : "refused-locked";
    },
    [restoreEditorState, isEmberTurnCurrent],
  );

  // A turn that auto-committed a build applies it from the terminal frame. A
  // recovered turn never had that frame, so the editor can still hold the graph
  // from before the drop and a later save would write it back over the commit.
  // Reading canonical is the same thing the reload used to do.
  const fetchChatRow = useCallback(
    async (chatIdOverride?: string | null) => {
      // A caller's own id wins. emberChatIdRef is assigned by a passive effect, so a
      // handler that just resolved an id is holding a better answer than the ref can give it for
      // another commit - and reading the ref there returns null and loses the read entirely.
      const chatId = (chatIdOverride ?? emberChatIdRef.current)?.trim();
      if (!chatId) {
        return null;
      }
      const response = await requestWithin(async (signal) => {
        const client = await getClient(credentialGetter, "sans-api-v1");
        if (signal.aborted) throw new Error("Proposal refresh cancelled");
        return client.get<EmberChatHistoryResponse>(
          `${EMBER_API_PREFIX}/chat-history`,
          {
            params: { ember_chat_id: chatId },
            timeout: ACCEPT_SETTLE_CEILING_MS,
            signal,
          },
        );
      });
      return response.data;
    },
    [credentialGetter],
  );

  // Keep a staged proposal only when its token or legacy owner turn proves it is different.
  const settleAcceptedProposal = useCallback(
    (
      ownerTurnId: string | null,
      acceptedToken: string | null,
      acceptedTurnId: string | null,
    ): boolean => {
      if (ownerTurnId) {
        const accepted = new Set(acceptedTurnIdsRef.current).add(ownerTurnId);
        acceptedTurnIdsRef.current = accepted;
        setAcceptedTurnIds(accepted);
      }
      const staged = stagedProposalMetadata.current;
      const differentProposal =
        staged === null
          ? acceptedTurnId !== null &&
            pendingProposalTurnIdRef.current !== null &&
            pendingProposalTurnIdRef.current !== acceptedTurnId
          : acceptedToken !== null
            ? proposalTokenOf(staged) !== acceptedToken
            : acceptedTurnId !== null &&
              staged.disposition !== "accepting" &&
              staged.owner_turn_id !== acceptedTurnId;
      if (differentProposal) {
        // Staging skips retagging while an Accept is pending, so the kept proposal still carries
        // the accepted one's tag, and with it that proposal's title and graph edits.
        if (workflowPermanentId && staged !== null)
          useWorkflowTitleStore
            .getState()
            .trackEmberMetadata(
              workflowPermanentId,
              `${emberChatIdRef.current}:${proposalTokenOf(staged)}`,
            );
        return false;
      }
      if (workflowPermanentId)
        useWorkflowTitleStore
          .getState()
          .trackEmberMetadata(workflowPermanentId, null);
      setPendingProposalTurnId(null);
      setProposedWorkflow(null);
      setPendingProposalMetadata(null);
      setPendingProposalRun(null);
      return true;
    },
    [setPendingProposalMetadata, workflowPermanentId],
  );

  // A follow-up turn that ends without a new draft no longer nulls a bypassed
  // proposal client-side; re-fetch the chat row instead, since the
  // backend (keep_pending_proposal) may have kept it alive server-side.
  // useCallback-stable: handleSend depends on it and is itself a dependency
  // of other effects, so a churning identity here would cascade into them.
  const applyChatRowProposal = useCallback(
    (
      row: EmberChatHistoryResponse,
      // The value of autoAcceptWrites when the READ was issued. A row fetched before a Turn off
      // landed describes the chat before that write, so it may not put auto-accept back on. The
      // read and the apply are separate functions here, so the caller carries the count.
      autoAcceptWritesAtRead?: number,
    ) => {
      if (
        autoAcceptWritesAtRead === undefined ||
        autoAcceptWritesAtRead === autoAcceptWrites.current
      ) {
        setAutoAccept(row.auto_accept ?? false);
      }
      const nextAcceptedTurnIds = new Set(acceptedTurnIdsRef.current);
      for (const turnId of row.accepted_turn_ids ?? []) {
        nextAcceptedTurnIds.add(turnId);
      }
      acceptedTurnIdsRef.current = nextAcceptedTurnIds;
      setAcceptedTurnIds(nextAcceptedTurnIds);
      const { proposal: nextProposal, turnId: proposalTurnId } =
        getPendingProposalFromHistory(row, nextAcceptedTurnIds);
      if (
        workflowPermanentId &&
        !useWorkflowYamlEditorStore.getState().pendingAccepts[
          workflowPermanentId
        ]
      )
        useWorkflowTitleStore
          .getState()
          .trackEmberMetadata(
            workflowPermanentId,
            nextProposal
              ? `${emberChatIdOf(row)}:${proposalTokenOf(row.proposed_workflow_metadata ?? null) ?? "legacy"}`
              : null,
          );
      setProposedWorkflow(nextProposal);
      setPendingProposalMetadata(
        nextProposal ? (row.proposed_workflow_metadata ?? null) : null,
      );
      setPendingProposalRun(
        nextProposal ? (row.proposed_workflow_run ?? null) : null,
      );
      setPendingProposalTurnId((currentTurnId) =>
        nextProposal ? (proposalTurnId ?? currentTurnId) : null,
      );
    },
    [setPendingProposalMetadata, workflowPermanentId],
  );

  // The apply route writes auto_accept best-effort after the version, so its 200 cannot vouch
  // for it. Reads that one field only: a whole-row resync could re-stage the cleared proposal.
  // A send does not write auto_accept, so it does not invalidate this read; setting writes do.
  const readBackAutoAccept = useCallback(() => {
    const scope = captureChatScope(chatScopeRefs);
    const writes = autoAcceptWrites.current;
    void fetchChatRow(scope.chatId)
      .then((row) => {
        if (
          row &&
          composerMountedRef.current &&
          !scope.navigated() &&
          autoAcceptWrites.current === writes
        )
          setAutoAccept(row.auto_accept ?? false);
      })
      .catch((error) =>
        logEmberRequestFailure("proposal_sync", error, scope.chatId),
      );
  }, [chatScopeRefs, fetchChatRow, logEmberRequestFailure]);

  const reconcileCanonicalWorkflow = useCallback(
    async (turnReservation?: symbol, signal?: AbortSignal) => {
      if (
        !workflowPermanentId ||
        canonicalRecoveryInFlight.current ||
        !turnReservation ||
        !isEmberTurnCurrent(turnReservation)
      )
        return;
      const pending = pendingCanonicalRecovery.current;
      if (!pending) return;
      if (pending.workflowPermanentId !== workflowPermanentId) return;
      const store = useWorkflowYamlEditorStore.getState();
      if (
        store.commitInProgress ||
        store.authoringInProgress ||
        (store.emberAcceptance && store.emberAcceptance !== turnReservation)
      ) {
        if (pending) pending.waitingForUnlock = true;
        return;
      }
      const reservation = turnReservation;
      if (pending) pending.waitingForUnlock = false;
      canonicalRecoveryInFlight.current = true;
      const generation = recoveryGeneration.current;
      const controller = new AbortController();
      canonicalRecoveryAbort.current = controller;
      const abort = () => controller.abort();
      signal?.addEventListener("abort", abort, { once: true });
      const timeout = setTimeout(
        abort,
        pending.retryAccept
          ? ACCEPT_SETTLE_CEILING_MS
          : CANONICAL_READ_TIMEOUT_MS,
      );
      try {
        const cancelled = new Promise<never>((_, reject) => {
          controller.signal.addEventListener(
            "abort",
            () =>
              reject(
                new Error("Canonical recovery read cancelled or timed out"),
              ),
            { once: true },
          );
          if (signal?.aborted) abort();
        });
        if (pending.draftChoice === "keep" && !pending.savedWorkflow) {
          pendingCanonicalRecovery.current = null;
          return true;
        }
        if (pending.savedWorkflow) {
          if (
            (pending.localDraftConflict || pending.hadGraphEdits) &&
            !pending.draftChoice
          ) {
            pending.localDraftConflict = true;
            return false;
          }
          if (pending.yaml && !useWorkflowYamlEditorStore.getState().active)
            useWorkflowYamlEditorStore.setState({
              active: true,
              ...pending.yaml,
            });
          const applied = applyWorkflowUpdate(
            pending.savedWorkflow,
            {
              persisted: true,
              applied: true,
              keepLocalGraph: pending.draftChoice === "keep",
            },
            reservation,
            pending.draftChoice === "discard"
              ? undefined
              : pending.preservedSettings,
            pending.draftChoice === "discard",
          );
          if (!applied) return false;
          const observedSave =
            (pending.savedFromApply === true ||
              pending.acceptedOutcomeConfirmed === true) &&
            !pending.gateAttempt?.wroteNothing;
          if (
            settleAcceptedProposal(
              pending.gateAttempt?.wroteNothing
                ? null
                : (pending.savedOwnerTurnId ??
                    (observedSave ? pending.acceptedTurnId : null) ??
                    null),
              pending.gateAttempt?.token ?? null,
              pending.acceptedTurnId ?? pending.savedOwnerTurnId ?? null,
            ) &&
            observedSave
          )
            setAcceptReceiptAnchor(gateReceiptAnchorRef.current);
          setGateFailure(
            pending.gateAttempt?.wroteNothing
              ? { kind: "changed", ...pending.gateAttempt }
              : null,
          );
          pendingCanonicalRecovery.current = null;
          readBackAutoAccept();
          return true;
        }
        if (pending.retryApply) {
          const applied = await Promise.race([cancelled, pending.retryApply()]);
          if (
            !isEmberTurnCurrent(reservation) ||
            pendingCanonicalRecovery.current !== pending
          )
            return;
          if (applied) pendingCanonicalRecovery.current = null;
          return applied;
        }
        const sameVersion = (canonical: WorkflowApiResponse) => {
          const baseline = pending.baseline;
          return Boolean(
            baseline &&
            baseline.workflow_id === canonical.workflow_id &&
            baseline.version === canonical.version &&
            baseline.modified_at === canonical.modified_at,
          );
        };
        const stillOnRecoveryChat = () =>
          emberChatIdRef.current === pending.chatId;
        const clearRecoveryProposal = () => {
          if (!stillOnRecoveryChat()) return;
          if (
            pending.keepProposalTurnId &&
            pendingProposalTurnIdRef.current === pending.keepProposalTurnId
          )
            return;
          setProposedWorkflow(null);
          setPendingProposalMetadata(null);
          setPendingProposalRun(null);
          setPendingProposalTurnId(null);
        };
        let noWriteRow: EmberChatHistoryResponse | null = null;
        let foreignClaimEnded = false;
        const autoAcceptWritesAtRead = autoAcceptWrites.current;
        const response = await Promise.race([
          cancelled,
          (async () => {
            let proposal: WorkflowApiResponse | null | undefined;

            if (pending.acceptChatId) {
              const client = await getClient(credentialGetter, "sans-api-v1");
              if (controller.signal.aborted || !isEmberTurnCurrent(reservation))
                throw new Error("Accept recovery read cancelled");
              const history =
                await readCredentialRecoveryHistory<EmberChatHistoryResponse>(
                  client,
                  workflowPermanentId,
                  {
                    params: { ember_chat_id: pending.acceptChatId },
                    signal: controller.signal,
                  },
                );
              if (
                controller.signal.aborted ||
                !isEmberTurnCurrent(reservation) ||
                pendingCanonicalRecovery.current !== pending
              )
                throw new Error("Accept recovery read cancelled");
              proposal = history.data.proposed_workflow;
              pending.acceptedOutcomeConfirmed ||= Boolean(
                !pending.gateAttempt?.wroteNothing &&
                pending.acceptedTurnId &&
                history.data.accepted_turn_ids?.includes(
                  pending.acceptedTurnId,
                ),
              );
              if (pending.acceptedOutcomeConfirmed && stillOnRecoveryChat()) {
                applyChatRowProposal(history.data, autoAcceptWritesAtRead);
              }
              const metadata = history.data.proposed_workflow_metadata;
              const attempt = pending.acceptAttempt;
              const remaining = history.data.proposed_claim_expires_in_seconds;
              const claimInactive =
                remaining === null ||
                (typeof remaining === "number" &&
                  Number.isFinite(remaining) &&
                  remaining <= 0);
              foreignClaimEnded = Boolean(
                pending.unattributedClaim &&
                claimInactive &&
                proposal &&
                metadata,
              );
              // Only this chat's own Accept may be re-sent; a foreign claim's hold never Accepts.
              pending.retryAcceptAvailable = Boolean(
                !pending.unattributedClaim &&
                claimInactive &&
                proposal &&
                attempt &&
                metadata &&
                metadata.owner_turn_id === attempt.owner_turn_id &&
                metadata.revision === attempt.revision &&
                metadata.disposition !== "accepting",
              );
              if (claimInactive && pending.gateAttempt?.wroteNothing) {
                noWriteRow = history.data;
                if (proposal) return { data: null, proposal };
                if (proposal === null && stillOnRecoveryChat()) {
                  applyChatRowProposal(history.data, autoAcceptWritesAtRead);
                  setGateFailure({ kind: "changed", ...pending.gateAttempt });
                }
              }
              if (pending.retryAccept && pending.retryAcceptAvailable) {
                pending.retryAccept = false;
                try {
                  const applied = await client.post<WorkflowApiResponse>(
                    `${EMBER_API_PREFIX}/apply-proposed-workflow`,
                    {
                      ember_chat_id: pending.acceptChatId,
                      auto_accept: pending.gateAttempt?.alwaysAccept ?? false,
                      owner_turn_id: attempt?.owner_turn_id,
                      revision: attempt?.revision,
                    },
                    {
                      timeout: ACCEPT_SETTLE_CEILING_MS,
                      signal: controller.signal,
                    },
                  );
                  if (
                    !controller.signal.aborted &&
                    isEmberTurnCurrent(reservation) &&
                    pendingCanonicalRecovery.current === pending
                  ) {
                    pending.savedWorkflow = applied.data;
                    pending.savedFromApply = true;
                    pending.savedOwnerTurnId = attempt?.owner_turn_id ?? null;
                  }
                } catch {
                  /* A retry cannot settle the original request's outcome. */
                } finally {
                  acceptApplies.current += 1;
                }
                return { data: null, proposal };
              }
              if (!claimInactive || proposal !== null)
                return { data: null, proposal };
            }
            const client = await getClient(credentialGetter);
            const readCanonical = async () => {
              if (controller.signal.aborted || !isEmberTurnCurrent(reservation))
                throw new Error("Canonical recovery read cancelled");
              return client.get<WorkflowApiResponse>(
                `/workflows/${workflowPermanentId}`,
                {
                  timeout: CANONICAL_READ_TIMEOUT_MS,
                  signal: controller.signal,
                },
              );
            };
            const canonical = await readCanonical();
            if (
              pending.acceptChatId &&
              (typeof canonical.data.workflow_id !== "string" ||
                proposal === undefined)
            )
              throw new Error("Accept recovery returned incomplete evidence");
            return { ...canonical, proposal };
          })(),
        ]);
        if (
          controller.signal.aborted ||
          !isEmberTurnCurrent(reservation) ||
          generation !== recoveryGeneration.current ||
          pendingCanonicalRecovery.current !== pending ||
          getSaveData()?.workflow.workflow_permanent_id !== workflowPermanentId
        )
          return;
        if (
          (pending.awaitingTurnId || pending.terminalConfirmed === false) &&
          !pending.terminalConfirmed
        )
          return false;
        if (noWriteRow && response.proposal && pending.gateAttempt) {
          if (stillOnRecoveryChat()) {
            applyChatRowProposal(noWriteRow, autoAcceptWritesAtRead);
            setGateFailure({ kind: "accept", ...pending.gateAttempt });
          }
          pendingCanonicalRecovery.current = null;
          return true;
        }
        // The server shows a tokened proposal only while the saved workflow still matches it, so
        // another writer whose claim ended beside it wrote nothing here.
        if (foreignClaimEnded) {
          pendingCanonicalRecovery.current = null;
          return true;
        }
        if (pending.acceptChatId) {
          if (response.proposal !== null) return false;
        }
        if (!response.data) return false;
        const canonicalUnchanged = sameVersion(response.data);
        const baseline = pending.baseline;
        const titleOnlyAdvance =
          baseline &&
          baseline.title !== response.data.title &&
          hashKey([
            {
              ...baseline,
              title: response.data.title,
              version: response.data.version,
              modified_at: response.data.modified_at,
            },
          ]) === hashKey([response.data]);
        if (pending.acceptChatId && pending.hadGraphEdits) {
          pending.savedWorkflow = response.data;
          pending.savedFromApply = false;
          pending.localDraftConflict = true;
          return false;
        }
        if (
          (pending.hadLocalEdits ||
            (pending.gateAttempt?.wroteNothing &&
              useWorkflowHasChangesStore.getState().hasChanges)) &&
          !pending.draftChoice &&
          !pending.cancellationRequested &&
          (pending.acceptChatId ||
            !canonicalUnchanged ||
            (pending.restoreRollback && pending.rollback?.snapshot))
        ) {
          pending.localDraftConflict = true;
          return false;
        }
        if (
          !pending.acceptChatId &&
          (titleOnlyAdvance ||
            (canonicalUnchanged && pending.draftChoice !== "discard"))
        ) {
          if (!pending.terminalConfirmed) return false;
          if (titleOnlyAdvance) {
            if (pending.rollback) pending.rollback.titlePersisted = true;
            onWorkflowPersisted?.(workflowPermanentId);
            withEmberAcceptance(reservation, () => {
              const titles = useWorkflowTitleStore.getState();
              if (pending.rollback?.snapshot)
                titles.restoreTitle(
                  pending.rollback.snapshot.title,
                  pending.rollback.snapshot.titleHasBeenGenerated,
                );
              titles.setTitleFromEmberIfDefault(response.data.title);
            });
          }
          if (
            pending.restoreRollback &&
            pending.rollback?.snapshot &&
            restoreTurnSnapshot(pending.rollback, reservation) !== "restored"
          )
            return;
          if (pending.restoreRollback) clearRecoveryProposal();
          pendingCanonicalRecovery.current = null;
          return true;
        }
        if (!canonicalUnchanged) {
          if (pending.rollback) pending.rollback.workflowPersisted = true;
          onWorkflowPersisted?.(workflowPermanentId);
        }
        if (pending?.yaml && !useWorkflowYamlEditorStore.getState().active) {
          useWorkflowYamlEditorStore.setState({
            active: true,
            ...pending.yaml,
          });
        }
        if (
          !applyWorkflowUpdate(
            response.data,
            { persisted: true, applied: true, fresh: true },
            reservation,
            pending.draftChoice === "discard"
              ? undefined
              : pending.preservedSettings,
            pending.draftChoice === "discard",
          )
        ) {
          if (pending) pending.waitingForUnlock = true;
          return;
        }
        if (pending) {
          if (
            !canonicalUnchanged &&
            !pending.endedInterrupted &&
            pending.rollback?.snapshot &&
            (pending.rollback.titlePersisted ||
              pending.rollback.workflowPersisted)
          )
            toast({
              title: "The draft could not be restored",
              description:
                "The Ember change was saved on the server. The saved workflow was loaded.",
              variant: "destructive",
            });
        }
        if (
          pending.acceptedOutcomeConfirmed &&
          pending.acceptedTurnId &&
          stillOnRecoveryChat() &&
          settleAcceptedProposal(
            pending.acceptedTurnId,
            pending.gateAttempt?.token ?? null,
            pending.acceptedTurnId,
          )
        )
          setAcceptReceiptAnchor(gateReceiptAnchorRef.current);
        clearRecoveryProposal();
        if (pending.acceptChatId && stillOnRecoveryChat())
          setGateFailure(
            pending.gateAttempt?.wroteNothing
              ? { kind: "changed", ...pending.gateAttempt }
              : null,
          );
        pendingCanonicalRecovery.current = null;
        return true;
      } catch (error) {
        console.warn("Failed to re-read the workflow after recovery:", error);
        if (
          isEmberTurnCurrent(reservation) &&
          pendingCanonicalRecovery.current === pending
        ) {
          toast({
            title: "Could not check the saved Ember change",
            description:
              "Your draft is retained. Reload to check the saved workflow before saving.",
            variant: "destructive",
          });
        }
      } finally {
        clearTimeout(timeout);
        signal?.removeEventListener("abort", abort);
        if (canonicalRecoveryAbort.current === controller) {
          canonicalRecoveryAbort.current = null;
          canonicalRecoveryInFlight.current = false;
        }
      }
    },
    [
      applyWorkflowUpdate,
      credentialGetter,
      getSaveData,
      workflowPermanentId,
      isEmberTurnCurrent,
      restoreTurnSnapshot,
      onWorkflowPersisted,
      settleAcceptedProposal,
      applyChatRowProposal,
      setPendingProposalMetadata,
      readBackAutoAccept,
    ],
  );
  reconcileCanonicalWorkflowRef.current = reconcileCanonicalWorkflow;
  const captureTurnSnapshot = useCallback((): TurnSnapshot => {
    const saveData = saveDataGetter.current();
    return {
      snapshot: captureEmberEditorState(editorSnapshotCaptureRef.current),
      settings: structuredClone(saveData?.settings),
      reviewBaseline: saveData
        ? reviewBaselineFromSaveData(saveData)
        : undefined,
      hadStagedDraft: false,
      workflowPersisted: false,
      titlePersisted: false,
    };
  }, []);
  // The canvas is snapshotted before the first draft lands so a failed or rejected turn restores it.
  applyInFlightDraftRef.current = (draft, turnId, reservation, recovery) => {
    if (recovery && !recovery.rollback) {
      recovery.rollback = captureTurnSnapshot();
      turnSnapshots.current.set(turnId, recovery.rollback);
    }
    if (
      !applyWorkflowUpdate(
        draft,
        { midTurnDraft: true },
        reservation,
        recovery?.preservedSettings,
      )
    )
      return false;
    if (recovery?.rollback) recovery.rollback.hadStagedDraft = true;
    return true;
  };

  useEffect(
    () =>
      useWorkflowYamlEditorStore.subscribe((state, previous) => {
        if (
          (previous.commitInProgress ||
            previous.emberAcceptance ||
            previous.authoringInProgress) &&
          !state.commitInProgress &&
          (!state.emberAcceptance ||
            state.emberAcceptance === emberReservation.current) &&
          !state.authoringInProgress &&
          pendingCanonicalRecovery.current?.waitingForUnlock
        ) {
          const reserved = [...recoveryPolls.current.values()].find((poll) =>
            poll.isReserved?.(),
          );
          if (reserved) reserved.retry?.();
        }
      }),
    [],
  );

  const { isPaneOnScreen } = useStudioShellContext();
  const chatOnScreen =
    isOpen &&
    (!docked || (Boolean(portalTarget) && isPaneOnScreen?.("ember") !== false));

  // Records the accepted turn (for the "Applied changes" relabel) before
  // clearing the pending-gate handle.
  // Takes an explicit owner when the caller held one: the `saved` gate survives a hydration
  // that clears pendingProposalTurnId, and without its own copy a confirmed save would clear
  // the gate with no turn to mark - a save that landed, reported as nothing.
  const handleAcceptWorkflow = (
    alwaysAccept: boolean = false,
    besideResult: boolean = true,
  ) => {
    const chatKey = emberChatIdRef.current?.trim() ?? "";
    const workflow = proposedWorkflow;
    if (!workflow || acceptUnresolved) return;
    const accepting = acceptWorkflow(workflow, alwaysAccept, besideResult);
    // A refused duplicate must not replace the pending accept that Turn off needs to wait for.
    acceptsInFlight.current.set(
      chatKey,
      Promise.allSettled([
        acceptsInFlight.current.get(chatKey),
        accepting,
      ]).then(() => undefined),
    );
    return accepting;
  };

  const acceptWorkflow = async (
    workflow: WorkflowApiResponse,
    alwaysAccept: boolean,
    besideResult: boolean,
  ) => {
    if (!workflowPermanentId) return;
    const acceptance = reserveEmberTurn("accept");
    if (!acceptance) return;
    emberReservation.current = acceptance;
    let recovering = false;
    setGateFailure(null);
    setIsAccepting(true);
    try {
      const saveData = saveDataGetter.current();
      const baseline = structuredClone(saveData?.workflow);
      const acceptAttempt = pendingProposalMetadata
        ? {
            owner_turn_id: pendingProposalMetadata.owner_turn_id,
            revision: pendingProposalMetadata.revision,
            disposition: pendingProposalMetadata.disposition,
          }
        : pendingProposalTurnId
          ? {
              owner_turn_id: pendingProposalTurnId,
              revision: 1,
              disposition: "review_untested" as const,
            }
          : null;
      // The test's output stands right above the chat's own Accept. Whoever accepts elsewhere confirms the result too
      // while that place is in view: the chat is on the screen at its end, and no later turn stands below the output.
      const outputInView =
        chatOnScreen &&
        isPinned &&
        messages[findLastTurnIndex(messages)]?.narrative?.turnId ===
          pendingProposalTurnId;
      if (
        (besideResult || outputInView) &&
        pendingProposalRun &&
        pendingProposalRun.workflow_run_id ===
          pendingProposalMetadata?.workflow_run_id &&
        showsRunOutput(pendingProposalRun)
      ) {
        useNextStepStore
          .getState()
          .confirmRun(pendingProposalRun.workflow_run_id);
      }
      const preservedSettings =
        structuredClone(saveData?.settings) ??
        (proposalPreservedSettings.current?.workflow === workflow
          ? proposalPreservedSettings.current.settings
          : undefined) ??
        (pendingProposalTurnId
          ? turnSnapshots.current.get(pendingProposalTurnId)?.settings
          : undefined);
      let chatId = emberChatIdRef.current?.trim() || null;
      // A pending accept belongs to its original chat, even if the pane switches or opens New chat.
      const startedOnChatId = chatId;
      const stillOnAcceptedChat = () => {
        const shown = emberChatIdRef.current?.trim() || null;
        return shown === startedOnChatId || shown === chatId;
      };
      if (!chatId) {
        try {
          chatId = await fetchLatestChatId();
        } catch (resolveError) {
          console.error(
            "Failed to resolve chat ID before applying proposal:",
            resolveError,
          );
          logEmberRequestFailure("proposal_sync", resolveError);
        }
      }

      if (!isEmberTurnCurrent(acceptance)) return;
      if (!chatId) {
        setGateFailure({
          kind: "accept",
          alwaysAccept,
          token: proposalTokenOf(pendingProposalMetadata),
          wroteNothing: false,
        });
        toast({
          title: "Accept failed",
          description:
            "Ember could not verify the current proposal. Please try again.",
          variant: "destructive",
        });
        return;
      }

      const snapshot: EmberAcceptSnapshot & CanonicalRecovery = {
        workflowPermanentId,
        chatId,
        acceptChatId: chatId,
        acceptAttempt,
        acceptedTurnId: acceptAttempt?.owner_turn_id ?? pendingProposalTurnId,
        gateAttempt: {
          alwaysAccept,
          token: proposalTokenOf(pendingProposalMetadata),
          wroteNothing: false,
        },
        baseline,
        preservedSettings,
        hadGraphEdits:
          useWorkflowTitleStore.getState().emberMetadataEdits[
            workflowPermanentId
          ]?.graphEdited === true,
        terminalConfirmed: true,
        waitingForUnlock: false,
        yaml: useWorkflowYamlEditorStore.getState().active
          ? {
              draft: useWorkflowYamlEditorStore.getState().draft,
              entrySnapshot:
                useWorkflowYamlEditorStore.getState().entrySnapshot,
            }
          : null,
      };
      if (
        !storePendingAccept(workflowPermanentId, {
          chatId,
          acceptAttempt,
          alwaysAccept,
        })
      ) {
        toast({
          title: "Accept unavailable",
          description:
            "Browser storage is unavailable. Free space or reload before accepting.",
          variant: "destructive",
        });
        return;
      }
      pendingCanonicalRecovery.current = snapshot;
      useWorkflowYamlEditorStore.setState((state) => ({
        pendingAccepts: {
          ...state.pendingAccepts,
          [workflowPermanentId]: { reservation: acceptance, snapshot },
        },
      }));
      try {
        const response = await requestWithin(async (signal) => {
          const client = await getClient(credentialGetter, "sans-api-v1");
          if (signal.aborted || !isEmberTurnCurrent(acceptance))
            throw new Error("Accept request cancelled");
          return client.post<WorkflowApiResponse>(
            `${EMBER_API_PREFIX}/apply-proposed-workflow`,
            {
              ember_chat_id: chatId,
              auto_accept: alwaysAccept,
              owner_turn_id: acceptAttempt?.owner_turn_id ?? null,
              revision: acceptAttempt?.revision ?? null,
            } as EmberApplyProposedWorkflowRequest,
            { timeout: ACCEPT_SETTLE_CEILING_MS, signal },
          );
        }).finally(() => {
          acceptApplies.current += 1;
          // Queries outlive the submitting editor, including on a lost response.
          for (const queryKey of [
            ["workflow", workflowPermanentId],
            ["workflows"],
            ["block-scripts", workflowPermanentId],
          ]) {
            void queryClient.invalidateQueries({ queryKey });
          }
        });
        onWorkflowPersisted?.(workflowPermanentId);
        captureEmberEvent(EMBER_EVENTS.proposalAccepted, {
          chat_id: chatId,
          auto: alwaysAccept,
          always_accept: alwaysAccept,
        });
        if (!isEmberTurnCurrent(acceptance)) return;
        // persisted=true loads as clean baseline; without it, Save would create a duplicate version.
        if (
          snapshot.hadGraphEdits ||
          !applyWorkflowUpdate(
            response.data,
            {
              persisted: true,
              applied: true,
              fresh: true,
            },
            acceptance,
            preservedSettings,
          )
        ) {
          noteAutoAcceptWrite();
          snapshot.localDraftConflict = snapshot.hadGraphEdits;
          snapshot.savedWorkflow = response.data;
          snapshot.savedFromApply = true;
          snapshot.savedOwnerTurnId = acceptAttempt?.owner_turn_id ?? null;
          recovering = true;
          setGateFailure({
            kind: "saved",
            savedWorkflow: response.data,
            ownerTurnId: acceptAttempt?.owner_turn_id ?? null,
            ...snapshot.gateAttempt!,
          });
          startRecoveryPoll(chatId, null, undefined, acceptance);
          return;
        }
        if (!stillOnAcceptedChat()) {
          return;
        }
        if (
          settleAcceptedProposal(
            acceptAttempt?.owner_turn_id ?? snapshot.acceptedTurnId ?? null,
            snapshot.gateAttempt!.token,
            snapshot.acceptedTurnId ?? null,
          )
        )
          setAcceptReceiptAnchor(gateReceiptAnchorRef.current);
        if (alwaysAccept) {
          setAutoAcceptFromWrite(true);
        } else {
          // A plain Accept writes auto_accept=false on the row, so reads taken before it are stale too.
          noteAutoAcceptWrite();
        }
        readBackAutoAccept();
      } catch (error) {
        const rejection = definitiveAcceptRejection(error);
        if (
          rejection &&
          (!isEmberTurnCurrent(acceptance) || getErrorStatus(error) === 404)
        ) {
          snapshot.definitiveRejection = rejection;
          finishEmberAcceptance(acceptance);
          return;
        }
        if (!isEmberTurnCurrent(acceptance)) return;
        snapshot.gateAttempt!.wroteNothing = applyWroteNothing(
          getErrorStatus(error),
        );
        if (snapshot.gateAttempt!.wroteNothing) {
          const settled = await reconcileCanonicalWorkflow(acceptance);
          if (rejection)
            toast({
              title: "Accept failed",
              description: rejection,
              variant: "destructive",
            });
          if (settled) return;
        }
        recovering = true;
        pendingCanonicalRecovery.current = snapshot;
        setGateFailure((current) =>
          current?.kind === "changed"
            ? current
            : { kind: "recover", ...snapshot.gateAttempt! },
        );
        startRecoveryPoll(chatId, null, undefined, acceptance);
      }
    } finally {
      if (isEmberOwnerCurrent(acceptance)) setIsAccepting(false);
      if (!recovering && isEmberTurnCurrent(acceptance)) {
        pendingCanonicalRecovery.current = null;
        finishEmberAcceptance(acceptance);
        if (emberReservation.current === acceptance)
          emberReservation.current = null;
      }
    }
  };

  // Try again may only re-send the proposal that failed. A reload that swapped
  // in a different one, or a legacy proposal with no token to prove it did not,
  // needs the user to review what is shown and Accept it fresh.
  const gateFailureKind =
    gateFailure?.kind === "accept" &&
    gateFailure.token !== proposalTokenOf(pendingProposalMetadata)
      ? "changed"
      : (gateFailure?.kind ?? null);
  const gateFailureRetryable =
    gateFailureKind === "reload" ||
    gateFailureKind === "recover" ||
    gateFailureKind === "saved" ||
    (gateFailureKind === "accept" &&
      gateFailure?.kind === "accept" &&
      gateFailure.token !== null);

  const resyncGeneration = useRef(0);
  const retryGateFailure = () => {
    if (!gateFailure) return;
    if (gateFailure.kind === "accept") {
      void handleAcceptWorkflow(gateFailure.alwaysAccept);
    } else if (outstandingAccept || pendingCanonicalRecovery.current) {
      recoveryControls?.retry();
    } else {
      void resyncProposalFromChatRow().then((row) => {
        if (row) setGateFailure(null);
      });
    }
  };

  const resolvePendingProposalTurnId = (): string | null =>
    pendingProposalTurnId ??
    latestTurnId.current ??
    getLatestDiffCardTurnId(messages);

  // A draft whose frame omitted the workflow never reached the canvas, so the
  // live canvas is already the right baseline.
  const getReviewBaseline = (
    turnId: string | null,
  ): WorkflowApiResponse | null => {
    const entry = turnId ? turnSnapshots.current.get(turnId) : null;
    return entry?.hadStagedDraft ? (entry.reviewBaseline ?? null) : null;
  };

  const handleRejectWorkflow = async (): Promise<boolean> => {
    if (acceptHoldReason !== null) {
      toast({ title: acceptHoldReason, variant: "destructive" });
      return false;
    }
    const scope = captureChatScope(chatScopeRefs);
    setGateFailure(null);
    const acceptance = reserveEmberTurn();
    if (!acceptance) return false;
    emberReservation.current = acceptance;
    let recovering = false;
    try {
      if (!(await clearProposedWorkflow(false)) || scope.navigated()) {
        return false;
      }
      // The staged proposal was rendered onto the canvas mid-turn (via
      // WORKFLOW_DRAFT). Reject must revert the canvas to the pre-submit
      // canvas state captured client-side at submit time.
      const turnId = resolvePendingProposalTurnId();
      const entry = turnId ? turnSnapshots.current.get(turnId) : null;
      if (entry?.snapshot && turnChangedCanvas(entry)) {
        if (restoreTurnSnapshot(entry, acceptance) !== "restored") {
          recovering = Boolean(
            createCanonicalRecovery(acceptance, {
              rollback: entry,
              restoreRollback: true,
              terminalConfirmed: true,
            }),
          );
          if (recovering)
            startRecoveryPoll(
              emberChatIdRef.current,
              null,
              crypto.randomUUID(),
              acceptance,
            );
          return false;
        }
      }
      if (turnId) {
        setRejectedTurnIds((prev) => new Set(prev).add(turnId));
      }
      setProposedWorkflow(null);
      setPendingProposalMetadata(null);
      setPendingProposalRun(null);
      setPendingProposalTurnId(null);
      captureEmberEvent(EMBER_EVENTS.proposalRejected, {
        chat_id: emberChatIdRef.current,
      });
      return true;
    } finally {
      if (!recovering && !pendingCanonicalRecovery.current?.acceptChatId) {
        finishEmberAcceptance(acceptance);
        if (emberReservation.current === acceptance)
          emberReservation.current = null;
      }
    }
  };

  const getErrorStatus = (error: unknown): number | undefined => {
    const response = (error as { response?: { status?: number } })?.response;
    return response?.status;
  };

  const fetchLatestChatId = async (): Promise<string | null> => {
    if (!workflowPermanentId) {
      return null;
    }
    const scope = captureChatScope(chatScopeRefs);
    const client = await getClient(credentialGetter, "sans-api-v1");
    const response =
      await readCredentialRecoveryHistory<EmberChatHistoryResponse>(
        client,
        workflowPermanentId,
        {
          params: { workflow_permanent_id: workflowPermanentId },
        },
      );
    if (scope.navigated()) return null;
    const latestChatId = emberChatIdOf(response.data) ?? null;
    setEmberChatId(latestChatId);
    return latestChatId;
  };

  const uploadEmberFile = useCallback(
    async (file: File): Promise<string> => {
      const client = await getClient(credentialGetter, "sans-api-v1");
      const formData = new FormData();
      formData.append("file", file);
      const response = await client.post<
        FormData,
        { data: { file_id: string } }
      >("/upload_file", formData, {
        headers: { "Content-Type": "multipart/form-data" },
      });
      return response.data.file_id;
    },
    [credentialGetter],
  );

  const uploadAttachment = useCallback(
    async (file: File) => {
      if (file.size > ATTACHMENT_SIZE_LIMIT_BYTES) {
        toast({
          variant: "destructive",
          title: "File too large",
          description: isVideoAttachment(file)
            ? `${file.name} exceeds the 30MB limit. Shorten or compress the clip, or attach ordered screenshots.`
            : `${file.name} exceeds the 30MB limit.`,
        });
        setPendingAttachments((prev) => [
          ...prev,
          {
            localId: crypto.randomUUID(),
            filename: file.name,
            status: "error",
            error: "over 30MB",
          },
        ]);
        return;
      }
      if (isVideoAttachment(file)) {
        toast({
          title: "Use a non-sensitive video",
          description:
            "Videos can be up to five minutes and 30MB. Remove passwords, one-time codes, API keys, and other secrets.",
        });
      }
      const uploadingCount = pendingAttachmentsRef.current.filter(
        (item) => item.status === "uploading",
      ).length;
      if (
        attachmentsRef.current.length + uploadingCount >=
        ATTACHMENT_COUNT_LIMIT
      ) {
        toast({
          variant: "destructive",
          title: "Too many files",
          description: `A message can carry up to ${ATTACHMENT_COUNT_LIMIT} files.`,
        });
        return;
      }
      const localId = crypto.randomUUID();
      setPendingAttachments((prev) => [
        ...prev,
        { localId, filename: file.name, status: "uploading" },
      ]);
      try {
        const fileId = await uploadEmberFile(file);
        if (!composerMountedRef.current || pageHiddenRef.current) {
          // Nothing can reach this file: the composer is gone, or the page was left while the upload
          // was still running, so page-exit cleanup never saw an id for it.
          setPendingAttachments((prev) =>
            prev.filter((item) => item.localId !== localId),
          );
          const abandoned: EmberAttachedFile = {
            file_id: fileId,
            filename: file.name,
            size_bytes: file.size,
            available: true,
          };
          void removeUnsentUploadRef
            .current(abandoned.file_id)
            .then((deleted) => {
              // A delete that never landed leaves the upload reachable only through a chip, so a
              // page that comes back gets one rather than losing the file.
              if (!deleted && composerMountedRef.current) {
                returnFilesToTrayRef.current([abandoned]);
              }
            });
          return;
        }
        setPendingAttachments((prev) =>
          prev.filter((item) => item.localId !== localId),
        );
        setAttachments((prev) => [
          ...prev.filter((item) => item.file_id !== fileId),
          {
            file_id: fileId,
            filename: file.name,
            size_bytes: file.size,
            available: true,
          },
        ]);
      } catch (error) {
        const typeRejection = getUploadTypeRejection(error);
        setPendingAttachments((prev) =>
          prev.map((item) =>
            item.localId === localId
              ? {
                  ...item,
                  status: "error",
                  error: typeRejection
                    ? "file type not allowed"
                    : "upload failed",
                }
              : item,
          ),
        );
        toast({
          variant: "destructive",
          title: "Upload failed",
          description: typeRejection
            ? `Could not attach ${file.name}. ${typeRejection}`
            : `Could not attach ${file.name}. Try again.`,
        });
      }
    },
    [uploadEmberFile],
  );

  const removeUnsentUpload = useCallback(
    async (fileId: string): Promise<boolean> => {
      try {
        const client = await getClient(credentialGetter, "sans-api-v1");
        await client.delete(`/files/${fileId}`);
        return true;
      } catch (error) {
        console.warn("Failed to delete removed attachment:", error);
        return false;
      }
    },
    [credentialGetter],
  );

  const deleteUnsentAttachment = useCallback(
    async (attached: EmberAttachedFile) => {
      if (await removeUnsentUpload(attached.file_id)) return;
      // The upload is still stored, so the chip comes back rather than leaving a
      // file nothing can reach.
      reclaimingFiles.current.delete(attached.file_id);
      returnFilesToTray([attached]);
      toast({
        title: "Could not remove file",
        description: `${attached.filename} is still attached. Try removing it again.`,
      });
    },
    [removeUnsentUpload, returnFilesToTray],
  );

  const removeUnsentUploadRef = useRef(removeUnsentUpload);
  removeUnsentUploadRef.current = removeUnsentUpload;
  const returnFilesToTrayRef = useRef(returnFilesToTray);
  returnFilesToTrayRef.current = returnFilesToTray;

  // Leaving the page skips React cleanup and cancels in-flight requests, so pagehide sends a keepalive
  // delete the browser completes after the page is gone; unmount covers in-app navigation.
  useEffect(() => {
    composerMountedRef.current = true;
    // The same Set for the component's lifetime; ids posted later are still visible through it.
    const posted = postedFileIds.current;
    const inFlight = inFlightFileIds.current;
    const reclaimed = reclaimingFiles.current;
    const deletions = new Map<string, Promise<boolean>>();
    const abandonedFiles = () => {
      const byId = new Map<string, EmberAttachedFile>();
      for (const attached of [
        ...attachmentsRef.current,
        ...(queuedPromptRef.current?.attachments ?? []),
        ...[...unpostedSendsRef.current].flat(),
      ]) {
        const fileId = attached.file_id;
        if (
          posted.has(fileId) ||
          inFlight.has(fileId) ||
          reclaimed.has(fileId)
        ) {
          continue;
        }
        byId.set(fileId, attached);
      }
      return [...byId.values()];
    };
    const onPageHide = () => {
      pageHiddenRef.current = true;
      for (const attached of abandonedFiles()) {
        reclaimed.set(attached.file_id, attached);
        deletions.set(
          attached.file_id,
          deleteUploadedFileOnPageExit(attached.file_id),
        );
      }
    };
    // A back/forward-cached page can be evicted without ever running cleanup, so pagehide deletes even
    // when the page may return; if it does, those files leave the tray instead of naming deleted uploads.
    const onPageShow = (event: PageTransitionEvent) => {
      pageHiddenRef.current = false;
      if (!event.persisted || deletions.size === 0) {
        return;
      }
      const attempts = [...deletions.entries()];
      deletions.clear();
      void Promise.all(
        attempts.map(async ([fileId, attempt]) => ({
          fileId,
          deleted: await attempt,
        })),
      ).then((results) => {
        // A delete the browser never completed leaves the upload reachable, so its file comes back
        // to the tray, even if a send in the meantime cleared it, and can be tried again.
        const kept: EmberAttachedFile[] = [];
        for (const { fileId, deleted } of results) {
          if (deleted) {
            continue;
          }
          const attached = reclaimed.get(fileId);
          reclaimed.delete(fileId);
          if (attached) {
            kept.push(attached);
          }
        }
        if (kept.length > 0 && composerMountedRef.current) {
          returnFilesToTrayRef.current(kept);
        }
        const gone = new Set(
          results.filter((result) => result.deleted).map((r) => r.fileId),
        );
        if (gone.size === 0 || !composerMountedRef.current) {
          return;
        }
        setAttachments((current) =>
          current.filter((attached) => !gone.has(attached.file_id)),
        );
        // Written through the ref and setter rather than updateQueuedPrompt so this effect keeps no
        // dependencies: its cleanup deletes uploads and must run only on unmount.
        const queued = queuedPromptRef.current;
        if (
          queued?.attachments?.some((attached) => gone.has(attached.file_id))
        ) {
          const kept = queued.attachments.filter(
            (attached) => !gone.has(attached.file_id),
          );
          const next = { ...queued, attachments: kept };
          queuedPromptRef.current = next;
          setQueuedPrompt(next);
          setMessages((prev) =>
            prev.map((message) =>
              message.id === queued.id
                ? {
                    ...message,
                    attachedFiles: kept.length > 0 ? kept : undefined,
                  }
                : message,
            ),
          );
        }
        toast({
          title: "Attachments removed",
          description:
            "Files staged before you left the page were deleted. Attach them again to send.",
        });
      });
    };
    window.addEventListener("pagehide", onPageHide);
    window.addEventListener("pageshow", onPageShow);
    return () => {
      window.removeEventListener("pagehide", onPageHide);
      window.removeEventListener("pageshow", onPageShow);
      composerMountedRef.current = false;
      for (const attached of abandonedFiles()) {
        void removeUnsentUploadRef.current(attached.file_id);
      }
    };
  }, []);

  const uploadDictationAudio = useCallback(
    async (
      audioBlob: Blob,
      reservation: symbol,
    ): Promise<EmberAudioUploadResponse> => {
      if (!workflowPermanentId) {
        throw new Error("Missing workflow permanent ID for audio upload.");
      }

      const client = await getClient(credentialGetter, "sans-api-v1");
      if (!isEmberTurnCurrent(reservation))
        throw new Error("Dictation upload cancelled");
      const formData = new FormData();
      formData.append("workflow_permanent_id", workflowPermanentId);
      const chatId = emberChatIdRef.current?.trim();
      if (chatId) {
        formData.append("ember_chat_id", chatId);
      }
      formData.append("file", audioBlob, `dictation-${Date.now()}.webm`);

      const response = await client.post<EmberAudioUploadResponse>(
        `${EMBER_API_PREFIX}/chat-audio`,
        formData,
        {
          headers: {
            "Content-Type": "multipart/form-data",
          },
        },
      );
      if (!isEmberTurnCurrent(reservation)) return response.data;
      setEmberChatId(emberChatIdOf(response.data));
      emberChatIdRef.current = emberChatIdOf(response.data);
      return response.data;
    },
    [credentialGetter, workflowPermanentId, isEmberTurnCurrent],
  );

  const rateAssistantTurn = useCallback(
    async (
      localMessageId: string,
      target: { messageId?: string; turnId?: string | null },
      rating: EmberMessageFeedbackRating | null,
      reason?: string,
    ) => {
      const chatId = emberChatIdRef.current?.trim();
      if (!chatId) {
        throw new Error("No chat to rate");
      }
      const client = await getClient(credentialGetter, "sans-api-v1");
      const response = await client
        .post<EmberMessageFeedbackResponse>(
          `${EMBER_API_PREFIX}/message-feedback`,
          {
            ember_chat_id: chatId,
            ember_chat_message_id: target.messageId ?? null,
            turn_id: target.turnId ?? null,
            rating,
            reason: reason ?? null,
          },
        )
        .catch((error: unknown) => {
          throw getErrorCode(error) === EMBER_OFF_CODE
            ? new FeedbackRefusedError(getErrorDetail(error))
            : error;
        });
      answerEpochRef.current += 1;
      setMessages((prev) =>
        prev.map((message) =>
          message.id === localMessageId
            ? {
                ...message,
                messageId: emberChatMessageIdOf(response.data),
                feedback: response.data.feedback,
              }
            : message,
        ),
      );
    },
    [credentialGetter],
  );

  const resyncProposalFromChatRow = useCallback(async () => {
    // Navigation stays open during a plain reload, so its result belongs only to
    // the chat that started it.
    const scope = captureChatScope(chatScopeRefs);
    const editor = useWorkflowYamlEditorStore.getState().editorOwner;
    const recoveryEpoch = recoveryGeneration.current;
    const autoAcceptWritesAtRead = autoAcceptWrites.current;
    const acceptAppliesAtRead = acceptApplies.current;
    // Try again on a `reload` with no attempt neither locks the card nor sets `isAccepting`, so
    // two of these can be in flight at once. Their chat scope is unchanged
    // between them, so only call identity separates a late answer from the current one - the same
    // guard `reconcileFailedAccept` carries, for the same reason.
    const generation = (resyncGeneration.current += 1);
    const superseded = () =>
      resyncGeneration.current !== generation ||
      !composerMountedRef.current ||
      recoveryGeneration.current !== recoveryEpoch ||
      useWorkflowYamlEditorStore.getState().editorOwner !== editor ||
      Boolean(editor && !editor.active);
    try {
      const row = await fetchChatRow();
      if (superseded() || scope.outlived()) {
        return null;
      }
      if (row) {
        const outlivedAccept = acceptApplies.current !== acceptAppliesAtRead;
        // A row read before an Accept settled still witnesses another writer's claim, but not the
        // proposal, nor an accepting claim: that is most likely the Accept that just settled.
        if (
          !outlivedAccept ||
          row.proposed_workflow_metadata?.disposition !== "accepting"
        )
          restoreAcceptFromHistory.current(row);
        if (!outlivedAccept) applyChatRowProposal(row, autoAcceptWritesAtRead);
        // This path does NOT clear staleCanvas. Only a persisted refresh the server gave us in
        // the same act does - applyWorkflowUpdate requires `persisted` AND `fresh` - because a
        // surviving proposal is not evidence the canvas is current.
      }
      return row;
    } catch (error) {
      console.error("Failed to resync pending proposal:", error);
      logEmberRequestFailure("proposal_sync", error, scope.chatId);
      if (!superseded() && !scope.outlived()) {
        if (!pendingCanonicalRecovery.current?.acceptChatId)
          setGateFailure({ kind: "reload", attempt: null });
      }
      return null;
    }
  }, [
    applyChatRowProposal,
    chatScopeRefs,
    fetchChatRow,
    logEmberRequestFailure,
  ]);

  // Unlike `resyncProposalFromChatRow`, a failed read here must not raise the `reload` gate or
  // overwrite the fresher proposal the terminal frame already carried.
  const backfillProposalRunFacts = useCallback(
    async (
      ownerTurnId: string | null,
      chatId: string,
      workflowRunId: string,
    ) => {
      const scope = captureChatScope(chatScopeRefs);
      try {
        const row = await fetchChatRow(chatId);
        if (
          !row?.proposed_workflow_run ||
          scope.outlived() ||
          (row.proposed_workflow_metadata?.owner_turn_id ?? null) !==
            ownerTurnId ||
          row.proposed_workflow_run.workflow_run_id !== workflowRunId
        ) {
          return;
        }
        setPendingProposalRun(row.proposed_workflow_run);
      } catch (error) {
        console.error("Failed to backfill proposal run facts:", error);
        logEmberRequestFailure("proposal_sync", error, chatId);
      }
    },
    [chatScopeRefs, fetchChatRow, logEmberRequestFailure],
  );

  const clearProposedWorkflow = async (
    autoAcceptValue: boolean,
  ): Promise<boolean> => {
    const reservation = emberReservation.current;
    if (!reservation || !isEmberTurnCurrent(reservation)) return false;
    // Resolves false when the pane switched to a chat this write did not touch, so callers leave it alone.
    // A pane still resolving its chat id reads null, or either id, until the next render; that is no switch.
    const startingChatId = emberChatIdRef.current?.trim() || null;
    const clearProposalByChatId = async (chatId: string): Promise<boolean> => {
      const client = await getClient(credentialGetter, "sans-api-v1");
      if (!isEmberTurnCurrent(reservation)) return false;
      await client.post<EmberClearProposedWorkflowRequest>(
        `${EMBER_API_PREFIX}/clear-proposed-workflow`,
        {
          ember_chat_id: chatId,
          auto_accept: autoAcceptValue,
          owner_turn_id: pendingProposalMetadata?.owner_turn_id ?? null,
          revision: pendingProposalMetadata?.revision ?? null,
        } as EmberClearProposedWorkflowRequest,
      );
      if (!isEmberTurnCurrent(reservation)) return false;
      const shownChatId = emberChatIdRef.current?.trim() || null;
      if (shownChatId !== chatId && shownChatId !== startingChatId) {
        return false;
      }
      setAutoAcceptFromWrite(autoAcceptValue);
      return true;
    };

    let chatId = startingChatId;
    if (!chatId) {
      try {
        chatId = await fetchLatestChatId();
      } catch (resolveError) {
        console.error(
          "Failed to resolve chat ID before clearing proposal:",
          resolveError,
        );
        logEmberRequestFailure("proposal_sync", resolveError);
        return false;
      }
    }

    if (!chatId) {
      return false;
    }

    try {
      return await clearProposalByChatId(chatId);
    } catch (error) {
      if (!isEmberTurnCurrent(reservation)) return false;
      const status = getErrorStatus(error);
      // A known chat must not fall back here: the latest chat can be someone else's row, and
      // clearing it deletes that chat's pending review. Retry only when this clear began before
      // the pane had a chat ID to name.
      if (status === 404 && !startingChatId) {
        try {
          const refreshedChatId = await fetchLatestChatId();
          if (refreshedChatId && refreshedChatId !== chatId) {
            return await clearProposalByChatId(refreshedChatId);
          }
        } catch (retryError) {
          console.error("Retry to clear proposed workflow failed:", retryError);
          logEmberRequestFailure("proposal_sync", retryError, chatId);
        }
      }
      if (status === 409) {
        await resyncProposalFromChatRow();
        return false;
      }
      console.error("Failed to clear proposed workflow:", error);
      logEmberRequestFailure("proposal_sync", error, chatId);
      toast({
        title: "Ember update failed",
        description: autoAcceptValue
          ? "Agent was applied, but auto-accept did not update."
          : "Failed to clear the Ember proposal. Please try again.",
        variant: "destructive",
      });
      return false;
    }
  };

  // The comparison's settle outlives the render that opened it, so it reads the live
  // handlers and gate lock rather than the ones captured at Review time.
  const reviewSettleRef = useRef({
    handleAcceptWorkflow,
    handleRejectWorkflow,
    proposedWorkflow,
    proposalToken: proposalTokenOf(pendingProposalMetadata),
    holdReason: null as string | null,
    acceptsEnabled: true,
    gateLocked: false,
  });
  reviewSettleRef.current = {
    handleAcceptWorkflow,
    handleRejectWorkflow,
    proposedWorkflow,
    proposalToken: proposalTokenOf(pendingProposalMetadata),
    holdReason: saveHoldReason,
    acceptsEnabled: !(
      emberChatId !== null && (turningOffCounts.get(emberChatId) ?? 0) > 0
    ),
    gateLocked: isLoading || isLoadingHistory,
  };

  // Accept and Reject from outside the chat (the comparison, the Doc view) settle here.
  const settleProposalFromOutside = (workflow: WorkflowApiResponse) => {
    // The chat stays mounted beside the comparison, so History or New chat can
    // move it on before the user decides; the decision must not then settle
    // that other chat's proposal.
    const scope = captureChatScope(chatScopeRefs);
    const originToken = proposalTokenOf(pendingProposalMetadata);
    return async (decision: "approve" | "reject"): Promise<boolean> => {
      if (scope.navigated()) {
        toast({
          title: "Review dismissed",
          description:
            "The chat changed while the comparison was open, so the proposal was left as is.",
        });
        return true;
      }
      const live = reviewSettleRef.current;
      // A later turn can replace the proposal while the comparison still shows this one;
      // the decision is about what was reviewed. Legacy proposals carry no token.
      const sameProposal =
        originToken !== null
          ? live.proposalToken === originToken
          : live.proposedWorkflow === workflow;
      if (!sameProposal) {
        toast({
          title: "Review dismissed",
          description:
            "The proposal changed while the comparison was open. Review the current one.",
        });
        return true;
      }
      // Mirrors the gate card, whose actions wait out loading.
      if (live.gateLocked) {
        toast({
          title: "Review dismissed",
          description:
            "Ember is still working on this proposal. Its status is shown in the chat.",
        });
        return true;
      }
      // The comparison shows this hold as its lock reason, and the gate holds both decisions in
      // the same states, including a proposal that could not be re-read.
      if (live.holdReason !== null) {
        toast({ title: live.holdReason, variant: "destructive" });
        return false;
      }
      if (decision === "reject") {
        return live.handleRejectWorkflow();
      }
      // The gate disables its accepts while Turn off is in flight.
      if (!live.acceptsEnabled) {
        return false;
      }
      // Accept refuses a locked editor without reporting back, so check first and
      // keep the comparison open.
      if (refuseMutationDuringYamlCommit()) {
        return false;
      }
      live.handleAcceptWorkflow(false, false);
      return true;
    };
  };

  const handleReviewWorkflow = (workflow: WorkflowApiResponse) => {
    // The draft is already staged on the canvas, so the comparison needs the
    // pre-submit snapshot (the same one Reject reverts to) as its baseline.
    const baseline = getReviewBaseline(resolvePendingProposalTurnId());
    onReviewWorkflow?.(workflow, settleProposalFromOutside(workflow), baseline);
  };

  useEffect(() => {
    if (onMessageCountChange) {
      onMessageCountChange(messages.length);
    }
  }, [messages.length, onMessageCountChange]);

  useEffect(() => {
    if (!workflowPermanentId) {
      stopRecoveryPolls();
      setMessages([]);
      discardQueuedPrompt();
      setEmberChatId(null);
      setProposedWorkflow(null);
      setPendingProposalMetadata(null);
      setPendingProposalRun(null);
      setPendingProposalTurnId(null);
      setAutoAccept(false);
      setWorkPlan([]);
      setNarrative(EMPTY_NARRATIVE);
      setAcceptReceiptAnchor(null);
      historyLoadedForRef.current = null;
      return;
    }

    if (historyLoadedForRef.current === workflowPermanentId) {
      return;
    }
    if (
      deferredStartupClaim.current?.workflowPermanentId !== workflowPermanentId
    )
      deferredStartupClaim.current = null;
    const isWorkflowSwitch = historyLoadedForRef.current !== null;
    // A poll armed against the outgoing chat must not apply history to the new
    // workflow. The state reset is only needed after a workflow was loaded;
    // writing fresh empty arrays on first mount can restart this async effect
    // before its history request records completion.
    stopRecoveryPolls();
    if (chatLinkRef.current?.workflowPermanentId !== workflowPermanentId)
      chatLinkRef.current = null;
    const stored = readStoredAccept(workflowPermanentId);
    const parked =
      useWorkflowYamlEditorStore.getState().pendingAccepts[workflowPermanentId];
    if (parked) {
      canonicalRecoveriesByWorkflow.delete(workflowPermanentId);
      const editor = useWorkflowYamlEditorStore.getState().editorOwner;
      useWorkflowYamlEditorStore.setState((state) => ({
        emberAcceptance: parked.reservation,
        lockKind: state.commitInProgress ? state.lockKind : "ember",
      }));
      emberReservation.current = parked.reservation;
      turnOwner.current = {
        reservation: parked.reservation,
        generation: recoveryGeneration.current,
        editor,
      };
      pendingCanonicalRecovery.current = parked.snapshot;
      startRecoveryPoll(
        parked.snapshot.chatId,
        null,
        undefined,
        parked.reservation,
      );
    }
    if (isWorkflowSwitch) {
      setAcceptReceiptAnchor(null);
      setRecoveredPauseFrames([]);
      setQuestionInteractions([]);
      setQuestionCancelToken(null);
      setEmberChatId(null);
      emberChatIdRef.current = null;
    }

    let isMounted = true;

    const fetchHistory = async () => {
      const loadSeq = beginHistoryLoad();
      setStartupFailed(false);
      repin();
      // A later navigation must not restore the old chat's auto-accept setting.
      const navEpochAtStart = chatNavEpochRef.current;
      const chatLink = chatLinkRef.current;
      const linkedChatId = parked || stored ? null : chatLink?.chatId;
      try {
        const client = await getClient(credentialGetter, "sans-api-v1");
        const readHistory = (chatId: string | null | undefined) =>
          readCredentialRecoveryHistory<EmberChatHistoryResponse>(
            client,
            workflowPermanentId,
            {
              params: {
                workflow_permanent_id: workflowPermanentId,
                ...(chatId ? { ember_chat_id: chatId } : {}),
                include_live_narrative: true,
              },
            },
            { retryTransientFailure: true },
          );
        const first = await readHistory(
          parked?.snapshot.chatId ?? stored?.chatId ?? linkedChatId,
        ).catch((error: unknown) => {
          // The folder guard answers 403 for a linked chat the user cannot read.
          if (
            linkedChatId &&
            error instanceof CredentialRecoveryHistoryError &&
            (error.status === 403 || error.status === 404)
          )
            return null;
          throw error;
        });

        if (!isMounted || chatNavEpochRef.current !== navEpochAtStart) return;

        // The server looks a chat id up across the whole org, so a linked chat
        // is kept only when the reply names this workflow.
        const keepFirst =
          first !== null &&
          (!linkedChatId ||
            (Boolean(emberChatIdOf(first.data)) &&
              first.data.workflow_permanent_id === workflowPermanentId));
        const response = keepFirst ? first : await readHistory(null);
        if (!isMounted || chatNavEpochRef.current !== navEpochAtStart) return;

        applyHistoryResponse(response.data);
        adoptRecoveredTurns(response.data, response.hadCredentialRecoveryToken);
        historyLoadedForRef.current = workflowPermanentId;
        if (chatLink) {
          chatLinkRef.current = null;
          setConsumedChatLink(chatLink.chatId);
        }
        if (!deferredStartupClaim.current)
          setStartupReadyFor(workflowPermanentId);
      } catch (error) {
        if (isMounted) setStartupFailed(true);
        console.error("Failed to load chat history:", error);
        logEmberRequestFailure("history_load", error);
      } finally {
        if (isMounted) {
          endHistoryLoad(loadSeq);
        }
      }
    };

    fetchHistory();

    return () => {
      isMounted = false;
    };
  }, [
    startupRetry,
    credentialGetter,
    initialAction?.nonce,
    adoptRecoveredTurns,
    repin,
    stopRecoveryPolls,
    startRecoveryPoll,
    updateQueuedPrompt,
    workflowPermanentId,
    applyHistoryResponse,
    beginHistoryLoad,
    endHistoryLoad,
    discardQueuedPrompt,
    logEmberRequestFailure,
    setPendingProposalMetadata,
  ]);

  // Set by a block's "Generate" arm step so the next send scopes regeneration to that block.
  const blockBuildTargetLabelRef = useRef<string | null>(null);
  // Set by a product affordance so the next send posts that typed action instead of prose.
  const productActionRef = useRef<ArmedProductAction | null>(null);
  const demonstrationMessageIdRef = useRef<string | null>(null);
  const demonstrationRecorder = useDemonstrationRecorder({
    workflowPermanentId,
    browserSessionId: liveBrowserSessionId,
    deleteFile: removeUnsentUpload,
    onDone: async ({ demonstrationId, actions, files }) => {
      const messageId =
        demonstrationMessageIdRef.current ??
        `demonstration-${crypto.randomUUID()}`;
      demonstrationMessageIdRef.current = messageId;
      const demonstrationItems = actions.map((action) => action.label);
      const doneText = demonstrationDoneText(demonstratesComputer);
      setMessages((prev) => {
        const doneMessage: ChatMessage = {
          id: messageId,
          sender: "user",
          content: doneText,
          kind: undefined,
          demonstrationItems,
        };
        return prev.some((message) => message.id === messageId)
          ? prev.map((message) =>
              message.id === messageId
                ? { ...message, ...doneMessage }
                : message,
            )
          : [...prev, doneMessage];
      });
      const action: ArmedProductAction = {
        action: "demonstrate",
        demonstrationId,
        demonstrationItems,
      };
      productActionRef.current = action;
      let sent = false;
      try {
        sent =
          (await handleSendRef.current?.(doneText, {
            optimisticMessageId: messageId,
            attachments: files.slice(0, ATTACHMENT_COUNT_LIMIT),
          })) ?? false;
      } finally {
        if (!sent) {
          if (productActionRef.current === action) {
            productActionRef.current = null;
          }
          setMessages((prev) =>
            prev.map((message) =>
              message.id === messageId
                ? {
                    ...message,
                    ...demonstrationStartMessage(
                      messageId,
                      demonstratesComputer,
                    ),
                    demonstrationItems: undefined,
                  }
                : message,
            ),
          );
        }
      }
      return sent;
    },
    // The demonstration goes on in the browser, which a Computer start left closed.
    onMacStartFailed: () => panesRef.current.openPane("browser"),
    onStartFailed: () => {
      noteDemonstrationStartFailed();
      const messageId = demonstrationMessageIdRef.current;
      demonstrationMessageIdRef.current = null;
      setMessages((prev) => prev.filter((message) => message.id !== messageId));
    },
  });
  const demonstrationUnavailableReason =
    demonstrationRecorder.unavailableReason;
  const demonstrationUnavailable = demonstrationUnavailableReason !== undefined;
  const isDemonstrating = demonstrationRecorder.phase !== "idle";
  // Busy without an id is the gap before recording starts. Done's send keeps the
  // id until Ember's turn ends, and Editor should be back for that build.
  const demonstrationActive =
    isDemonstrating ||
    (demonstrationRecorder.busy && !demonstrationRecorder.demonstrationId);
  const editorHiddenForDemonstrationRef = useRef(false);
  useEffect(() => {
    if (demonstrationActive || !editorHiddenForDemonstrationRef.current) return;
    editorHiddenForDemonstrationRef.current = false;
    reopenEditor();
  }, [demonstrationActive, reopenEditor]);
  useEffect(() => {
    if (
      !isDemonstrating ||
      !demonstrationRecorder.demonstrationId ||
      historyLoadedForRef.current !== workflowPermanentId ||
      demonstrationMessageIdRef.current
    ) {
      return;
    }
    const messageId = `demonstration-${crypto.randomUUID()}`;
    demonstrationMessageIdRef.current = messageId;
    setMessages((prev) => [
      ...prev,
      demonstrationStartMessage(messageId, demonstratesComputer),
    ]);
  }, [
    demonstrationRecorder.demonstrationId,
    demonstratesComputer,
    isDemonstrating,
    isLoadingHistory,
    workflowPermanentId,
  ]);
  const demonstrationItems = demonstrationRecorder.actions.map(
    (action) => action.label,
  );
  const { navigate: navigateRecording, start: startRecording } =
    demonstrationRecorder;
  const echoSenderForArmedAction = (): EmberChatSender =>
    isProductAuthoredAction(productActionRef.current) ? "product" : "user";
  // True only while a block-build turn is actually in flight (not a turn it queued behind).
  const blockGenInFlightRef = useRef(false);

  // Disposal path that hands the queued text back to the composer as an
  // editable draft; Remove (keepText: false) and the drain effect's duplicate
  // drop are the paths that discard it. Reads the synchronous ref, not state, so
  // a stop can clear the queue before isLoading flips and the drain effect runs.
  const restoreQueuedPromptToComposer = useCallback(
    ({ keepText = true }: { keepText?: boolean } = {}) => {
      const queued = queuedPromptRef.current;
      if (!queued) {
        return;
      }

      // A product action's queued text is the server's receipt, not words the user wrote, so
      // handing it back as an editable draft would repost it as a user message.
      const wasProductAuthoredAction = isProductAuthoredAction(
        productActionRef.current,
      );

      updateQueuedPrompt(null);
      // Drop the queued block-build target and end-to-end action so neither leaks into the next
      // message. Deferring paths (queue_working / queue_live_browser) keep the action armed on
      // purpose; only abandoning the message disarms it.
      blockBuildTargetLabelRef.current = null;
      productActionRef.current = null;
      setMessages((prev) => prev.filter((message) => message.id !== queued.id));
      // Text half-typed in the composer was going to be added to the queued message, so it
      // follows the queued text rather than replacing it.
      if (keepText && !wasProductAuthoredAction) {
        restoreTextToComposer(queued.content);
      }
      forgetLateSavedLogins(queued.content);
      // The files belong to the queued message, so they return to the tray whether it is edited
      // or removed. Without this the resubmitted message silently goes out with no attachment.
      returnFilesToTray(queued.attachments ?? []);
      // A pick made after queueing is the newer choice, so it stays.
      if (queued.selectedSkillName)
        setPickedSkill(
          (current) => current ?? queued.selectedSkillName ?? null,
        );
      window.requestAnimationFrame(() => {
        textareaRef.current?.focus();
        adjustTextareaHeight();
      });
    },
    [
      adjustTextareaHeight,
      forgetLateSavedLogins,
      restoreTextToComposer,
      returnFilesToTray,
      updateQueuedPrompt,
    ],
  );

  const restoreSteersToComposer = useCallback(
    (steers: PendingSteer[]) => {
      if (steers.length === 0) return;
      restoreTextToComposer(steers.map((steer) => steer.text).join("\n"));
    },
    [restoreTextToComposer],
  );

  // A steer the turn never received drains as the next turn, ahead of anything typed since.
  const requeueSteers = useCallback(
    (steers: PendingSteer[]) => {
      if (steers.length === 0) return;
      const text = steers.map((steer) => steer.text).join("\n");
      const queued = queuedPromptRef.current;
      if (queued === null) {
        updateQueuedPrompt({
          origin: "typed",
          id: crypto.randomUUID(),
          content: text,
          reason: "working",
        });
      } else if (queued.origin === "typed") {
        updateQueuedPrompt({
          ...queued,
          content: appendQueuedText(text, queued.content),
        });
      } else {
        restoreSteersToComposer(steers);
      }
    },
    [restoreSteersToComposer, updateQueuedPrompt],
  );
  requeueSteersRef.current = requeueSteers;

  const sendQueuedPromptNow = useCallback(async () => {
    const prompt = queuedPromptRef.current;
    const followed = followedTurnRef.current;
    // The live pair can be left from another chat, and a token is only valid with its own chat id.
    const streaming = inFlightRef.current;
    const cancelToken = streaming
      ? pendingCancelToken.current
      : followed?.cancelToken;
    const chatId = streaming ? turnChatIdRef.current : followed?.chatId;
    if (!prompt || !canSendQueuedPromptNow(prompt) || !cancelToken || !chatId)
      return;
    const steer: PendingSteer = {
      steerId: crypto.randomUUID(),
      text: prompt.content,
      cancelToken,
      sentAt: new Date().toISOString(),
    };
    updateQueuedPrompt(null);
    pendingSteersRef.current = [...pendingSteersRef.current, steer];
    setPendingSteers(pendingSteersRef.current);
    try {
      const client = await getClient(credentialGetter, "sans-api-v1");
      await client.post(`${EMBER_API_PREFIX}/steer`, {
        ember_chat_id: chatId,
        cancel_token: cancelToken,
        steer_id: steer.steerId,
        message: steer.text,
      } satisfies EmberSteerRequest);
    } catch (error) {
      const status = (error as { response?: { status?: number } })?.response
        ?.status;
      // Without a response the server may have recorded it, so delivery or the turn's end settles it.
      if (status === undefined) return;
      const refused = takePendingSteers(
        (pending) => pending.steerId === steer.steerId,
      );
      requeueSteers(refused);
      // 409 means the turn ended or is full, so the message simply goes out as the next turn.
      if (refused.length > 0 && status !== 409) {
        toast({
          variant: "destructive",
          title: "Couldn't send now",
          description: "Your message is queued for when Ember finishes.",
        });
      }
    }
  }, [credentialGetter, requeueSteers, takePendingSteers, updateQueuedPrompt]);

  // A confirmed credential deletion cannot be undone, so Stop does nothing while it runs.
  const stopBlockedByDeletionRef = useRef(false);
  const cancelSend = useCallback(
    async (
      source: EmberCancelSource,
      // A stop control must not fire before the turn is observably running, or a fast
      // double-click on Send is "send, then cancel". The deliberate gestures -- Escape,
      // and a block's own cancel -- are exempt, so a turn that hangs before its first
      // frame is still stoppable rather than leaving every path dead for that window.
      { requireArmed = true }: { requireArmed?: boolean } = {},
    ) => {
      if (stopBlockedByDeletionRef.current) return;
      stopCount.current += 1;
      // A card stays clickable while its turn stops, so a login saved from it later must not restart the turn.
      if (narrativeRef.current.turnId)
        stoppedTurnIds.current.add(narrativeRef.current.turnId);
      // A stop must never let a queued message auto-fire. Hand its text back to
      // the composer synchronously, before isLoading flips and the drain effect
      // would otherwise send it as a fresh turn.
      restoreQueuedPromptToComposer();
      restoreSteersToComposer(takePendingSteers(() => true));

      if (requireArmed && !turnObservablyRunningRef.current) return;

      // Capture upfront so the 15s timer below can't latch onto a next turn's controller.
      const controllerAtCancel = streamingAbortController.current;
      const followed = followedTurnRef.current;
      if (!controllerAtCancel && followed?.cancelToken) {
        setIsStopping(true);
        setFollowedStopNotice(null);
        // The followed turn keeps running on the server either way, so the
        // poll stays attached and still lands the turn's own outcome row.
        let safetyTimer: ReturnType<typeof setTimeout> | null = null;
        const settleUnconfirmed = (content: string) => {
          if (safetyTimer !== null) clearTimeout(safetyTimer);
          if (cancelSafetyTimer.current === safetyTimer)
            cancelSafetyTimer.current = null;
          if (followedTurnRef.current?.turnId !== followed.turnId) return;
          setIsStopping(false);
          setFollowedStopNotice({ turnId: followed.turnId, content });
        };
        if (cancelSafetyTimer.current !== null) {
          clearTimeout(cancelSafetyTimer.current);
        }
        safetyTimer = setTimeout(
          () => settleUnconfirmed(STOP_UNCONFIRMED_NOTICE),
          15_000,
        );
        cancelSafetyTimer.current = safetyTimer;
        try {
          const client = await getClient(credentialGetter, "sans-api-v1");
          await client.post<void>(
            `${EMBER_API_PREFIX}/cancel`,
            {
              cancel_token: followed.cancelToken,
              source,
            } satisfies EmberCancelRequest,
            { timeout: 15_000 },
          );
          captureEmberEvent(EMBER_EVENTS.turnCancelled, {
            chat_id: followed.chatId,
          });
        } catch (error) {
          console.warn("Ember cancel POST failed", error);
          logEmberRequestFailure("cancel", error, followed.chatId);
          settleUnconfirmed(STOP_NOT_SENT_NOTICE);
        }
        return;
      }
      const reservation = emberReservation.current;
      if (
        !controllerAtCancel ||
        !reservation ||
        !isEmberTurnCurrent(reservation)
      )
        return;

      const cancelToken = pendingCancelToken.current;
      pendingCancelToken.current = null;
      // After the token check, not before: a turn that already finished has no
      // token, and claiming "Stopping…" for a cancel that never goes out would
      // rely on the isLoading reset as its only way back.
      if (!cancelToken) {
        canonicalRecoveryAbort.current?.abort();
        return;
      }

      setIsStopping(true);

      cancelInFlightController.current = controllerAtCancel;

      // The backend is still running when this fires, so it cannot report what the
      // turn recorded; the persisted row stays authoritative on reload.
      const appendStopUnconfirmedNotice = (content: string) => {
        setMessages((prev) => [
          ...prev,
          {
            id: `${Date.now()}-cancel`,
            sender: "ai",
            content,
            timestamp: new Date().toISOString(),
            kind: "status_notice",
          },
        ]);
        // Otherwise the working bubble freezes mid-state next to the notice.
        setNarrative(EMPTY_NARRATIVE);
      };

      let cancelRequestStarted = false;
      let settled = false;
      const isCurrent = () =>
        !settled &&
        isEmberTurnCurrent(reservation) &&
        streamingAbortController.current === controllerAtCancel &&
        !controllerAtCancel.signal.aborted;
      const abortUnconfirmed = (content: string) => {
        if (!isCurrent()) return;
        settled = true;
        if (cancelSafetyTimer.current !== null) {
          clearTimeout(cancelSafetyTimer.current);
          cancelSafetyTimer.current = null;
        }
        appendStopUnconfirmedNotice(content);
        controllerAtCancel.abort();
      };
      if (cancelSafetyTimer.current !== null) {
        clearTimeout(cancelSafetyTimer.current);
      }
      cancelSafetyTimer.current = setTimeout(
        () =>
          abortUnconfirmed(
            cancelRequestStarted
              ? STOP_UNCONFIRMED_NOTICE
              : STOP_NOT_SENT_NOTICE,
          ),
        15_000,
      );
      try {
        const client = await getClient(credentialGetter, "sans-api-v1");
        if (!isCurrent()) return;
        cancelRequestStarted = true;
        await client.post<void>(
          `${EMBER_API_PREFIX}/cancel`,
          { cancel_token: cancelToken, source } as EmberCancelRequest,
          { timeout: 15_000, signal: controllerAtCancel.signal },
        );
        captureEmberEvent(EMBER_EVENTS.turnCancelled, {
          chat_id: emberChatIdRef.current,
        });
      } catch (error) {
        if (!isCurrent()) return;
        console.warn("Workflow copilot cancel POST failed", error);
        logEmberRequestFailure("cancel", error);
        abortUnconfirmed(STOP_NOT_SENT_NOTICE);
      }
    },
    [
      captureEmberEvent,
      credentialGetter,
      isEmberTurnCurrent,
      logEmberRequestFailure,
      restoreQueuedPromptToComposer,
      restoreSteersToComposer,
      takePendingSteers,
    ],
  );

  // Stream cleanup ends the Stop spinner; recovery separately confirms whether
  // the backend cancelled or committed the turn.
  useEffect(() => {
    const resume = () => {
      if (
        !composerMountedRef.current ||
        !workflowPermanentId ||
        pendingCanonicalRecovery.current
      )
        return;
      const parked = canonicalRecoveriesByWorkflow.get(workflowPermanentId);
      if (!parked) return;
      const state = useWorkflowYamlEditorStore.getState();
      if (
        state.commitInProgress ||
        state.emberAcceptance ||
        state.authoringInProgress
      )
        return;
      const reservation = reserveEmberTurn();
      if (!reservation) return;
      canonicalRecoveriesByWorkflow.delete(workflowPermanentId);
      createCanonicalRecovery(reservation, {
        ...parked,
        hadLocalEdits:
          parked.hadLocalEdits ||
          useWorkflowHasChangesStore.getState().hasChanges ||
          (state.active &&
            (state.stale || state.draft !== state.entrySnapshot)),
      });
      startRecoveryPoll(
        parked.poll?.chatId ?? null,
        parked.poll?.turnId ?? null,
        parked.poll?.requestId ?? crypto.randomUUID(),
        reservation,
        parked.poll?.ownsTurn,
      );
    };
    resume();
    return useWorkflowYamlEditorStore.subscribe(resume);
  }, [
    workflowPermanentId,
    reserveEmberTurn,
    createCanonicalRecovery,
    startRecoveryPoll,
  ]);

  useEffect(() => {
    if (!isLoading) {
      setIsStopping(false);
    }
  }, [isLoading]);

  useEffect(() => {
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key !== "Escape" || !isOpen) {
        return;
      }
      if (isDemonstrating || credentialModalOpen) return;
      // A focused list or dialog gets the first Escape. A tooltip also consumes
      // Escape but never takes focus, so it must not block stopping the turn.
      if (
        event.defaultPrevented &&
        event.target instanceof Element &&
        event.target.closest("[role=listbox], [role=menu], [role=dialog]")
      ) {
        return;
      }
      // Dismissing an IME conversion candidate fires Escape with isComposing
      // set; the user is editing text, not stopping their turn.
      if (event.isComposing || stopBlockedByDeletionRef.current) {
        return;
      }
      if (queuedPrompt) {
        // Editing waits for the question: the composer is its answer until then.
        if (!answeringQuestionRef.current) restoreQueuedPromptToComposer();
        return;
      }
      if (isLoading) {
        cancelSend("escape_key", { requireArmed: false });
      }
    };

    window.addEventListener("keydown", handleKeyDown);
    return () => {
      window.removeEventListener("keydown", handleKeyDown);
    };
  }, [
    restoreQueuedPromptToComposer,
    cancelSend,
    isLoading,
    isOpen,
    isDemonstrating,
    credentialModalOpen,
    queuedPrompt,
  ]);

  const [isSubmittingQuestion, setIsSubmittingQuestion] = useState(false);
  const [confirmingDeletion, setConfirmingDeletion] =
    useState<QuestionInteraction | null>(null);
  const submittingQuestion = useRef(false);
  const handleQuestionAnswer = useCallback(
    async (
      interaction: QuestionInteraction,
      response:
        | QuestionResponse
        | { credential_ids: string[] }
        | { yaml_definition: string },
      path = `${EMBER_API_PREFIX}/question-response`,
      // A caller that passes these reports a failure itself, so no toast is shown here.
      report?: {
        onRecorded: (recorded: QuestionInteraction) => void;
        onFailed: (error: unknown) => void;
      },
    ) => {
      if (!emberChatId || submittingQuestion.current || acceptUnresolved)
        return false;
      if (
        !streamingAbortController.current &&
        !startRecoveryPoll(
          emberChatId,
          interaction.turn_id,
          undefined,
          undefined,
          true,
        )
      )
        return false;
      const reservation = emberReservation.current;
      if (!reservation || !isEmberTurnCurrent(reservation)) return false;
      submittingQuestion.current = true;
      answerEpochRef.current += 1;
      setIsSubmittingQuestion(true);
      try {
        const client = await getClient(credentialGetter, "sans-api-v1");
        if (!isEmberTurnCurrent(reservation)) return false;
        const accepted = await client.post<QuestionInteraction>(path, {
          ember_chat_id: emberChatId,
          interaction_id: interaction.interaction_id,
          ...response,
        });
        // The turn can end before this answer arrives, and the caller still needs the result.
        report?.onRecorded(accepted.data);
        if (
          !isEmberTurnCurrent(reservation) ||
          emberChatIdRef.current !== emberChatId
        )
          return true;
        // A stream frame that resolved this question first is newer than the ack; it can carry the group id.
        setQuestionInteractions((current) =>
          current.map((item) =>
            item.interaction_id === interaction.interaction_id &&
            item.status === "pending"
              ? accepted.data
              : item,
          ),
        );
        // A history read that started before the ack still carries the question as pending.
        answerEpochRef.current += 1;
        setIsLoading(true);
        if (!streamingAbortController.current) {
          startRecoveryPoll(
            emberChatId,
            interaction.turn_id,
            undefined,
            undefined,
            true,
          );
        }
        return true;
      } catch (error) {
        report?.onFailed(error);
        if (!isEmberTurnCurrent(reservation)) return false;
        if (!report)
          toast({
            title: "Could not send your response",
            description:
              getErrorCode(error) === EMBER_OFF_CODE
                ? getErrorDetail(error)
                : "Please check the question and try again.",
            variant: "destructive",
          });
        // A lost response may still have been accepted, so return only once history says what happened.
        if (emberChatIdRef.current === emberChatId)
          await loadChatInPlace(emberChatId);
        return false;
      } finally {
        submittingQuestion.current = false;
        if (composerMountedRef.current) setIsSubmittingQuestion(false);
      }
    },
    [
      acceptUnresolved,
      credentialGetter,
      isEmberTurnCurrent,
      emberChatId,
      loadChatInPlace,
      startRecoveryPoll,
    ],
  );

  const copyInFlight = useRef(false);
  const [copyingInteractionId, setCopyingInteractionId] = useState<
    string | null
  >(null);
  const makeWorkflowCopy = async (
    interaction: QuestionInteraction,
    createWorkflow: CreateWorkflow,
  ) => {
    const review = interaction.workflow_copy_review;
    if (!review || copyInFlight.current) return;
    copyInFlight.current = true;
    setCopyingInteractionId(interaction.interaction_id);
    const stops = stopCount.current;
    const stillWanted = () =>
      composerMountedRef.current &&
      emberChatIdRef.current === emberChatId &&
      stopCount.current === stops &&
      !stoppedTurnIds.current.has(interaction.turn_id);
    try {
      const client = await getClient(credentialGetter);
      const { data: source } = await client.get<WorkflowApiResponse>(
        `/workflows/${review.workflow_permanent_id}`,
      );
      if (!stillWanted()) return;
      const { request, blankedHeaderNames } = convertForDuplicate(source);
      // The mutation shows its own failure toast.
      await createWorkflow({
        ...request,
        _note: blankedHeadersToast(blankedHeaderNames, "duplicate"),
        _save: async (yaml) => {
          let copied: WorkflowCopyReview | undefined;
          let refusal: string | undefined;
          await handleQuestionAnswer(
            interaction,
            { yaml_definition: yaml },
            `${EMBER_API_PREFIX}/workflow-copy`,
            {
              onRecorded: (recorded) => {
                copied = recorded.workflow_copy_review;
              },
              onFailed: (error) => {
                refusal = copyAnswerFailure(error);
              },
            },
          );
          // After a Stop the copy is still saved, and the card's receipt links it.
          if (!stillWanted()) return null;
          const failure = refusal ?? copied?.failure;
          if (failure) throw new Error(failure);
          return copied?.copy_workflow_permanent_id ?? null;
        },
      }).catch(() => undefined);
    } catch (error) {
      if (!stillWanted()) return;
      toast({
        variant: "destructive",
        title: "Agent not copied",
        description: getErrorDetail(error) ?? "The agent could not be read.",
      });
    } finally {
      copyInFlight.current = false;
      setCopyingInteractionId(null);
    }
  };

  const navigateDemonstration = useCallback(
    (url: string) => {
      const normalizedUrl = normalizeHttpUrl(url);
      if (!normalizedUrl) {
        toast({
          variant: "destructive",
          title: "Enter an http(s) URL",
        });
        return;
      }
      void navigateRecording(normalizedUrl);
    },
    [navigateRecording],
  );
  useEffect(() => {
    const browserSessionId = demonstrationRecorder.browserLost
      ? null
      : (liveBrowserSessionId ?? null);
    useRecordingLauncherStore.setState({
      demonstrationBrowserSessionId: isDemonstrating ? browserSessionId : null,
      demonstrationRecordingBrowserSessionId:
        demonstrationRecorder.phase === "recording" ? browserSessionId : null,
      navigateDemonstration:
        demonstrationRecorder.phase === "recording" && browserSessionId
          ? navigateDemonstration
          : null,
      demonstration:
        demonstrationRecorder.phase === "idle"
          ? null
          : {
              phase: demonstrationRecorder.phase,
              actionCount: demonstrationRecorder.actionCount,
              interrupted: demonstrationRecorder.browserRestarted,
              insertion: demonstrationRecorder.insertion ?? null,
            },
    });
    return () =>
      useRecordingLauncherStore.setState({
        demonstrationBrowserSessionId: null,
        demonstrationRecordingBrowserSessionId: null,
        navigateDemonstration: null,
        demonstration: null,
      });
  }, [
    demonstrationRecorder.phase,
    demonstrationRecorder.actionCount,
    demonstrationRecorder.browserRestarted,
    demonstrationRecorder.browserLost,
    demonstrationRecorder.insertion,
    isDemonstrating,
    liveBrowserSessionId,
    navigateDemonstration,
  ]);

  const hasPendingQuestion = questionInteractions.some(
    (item) => item.status === "pending",
  );
  const trayQuestion = questionInteractions.find(
    (item) => item.status === "pending",
  );
  const trayDraftOwnerTurnId =
    trayQuestion?.account_group_review?.saves_draft === true
      ? trayQuestion.account_group_review.proposal_owner_turn_id
      : null;
  const trayDraftTurn = trayDraftOwnerTurnId
    ? (messages.find(
        (message) => message.narrative?.turnId === trayDraftOwnerTurnId,
      )?.narrative ?? null)
    : null;
  const settledDraftSaves = useRef(new Set<string>());
  const pendingDraftSaves = useRef(new Set<string>());
  // Approving a draft run card saves the proposal as a new version, the same write Accept makes.
  useEffect(() => {
    for (const item of questionInteractions) {
      const review = item.account_group_review;
      if (
        !review?.saves_draft ||
        !review.proposal_owner_turn_id ||
        review.proposal_revision == null
      )
        continue;
      const token = `${review.proposal_owner_turn_id}:${review.proposal_revision}`;
      if (review.saved_version == null) {
        pendingDraftSaves.current.add(token);
        continue;
      }
      // Only a card seen pending in this session moves the page to its run; reopening an old chat must not.
      // The save is recorded before the run is linked, so this waits for the run id.
      if (pendingDraftSaves.current.has(token) && review.workflow_run_id) {
        pendingDraftSaves.current.delete(token);
        focusTurnRun(review.workflow_run_id);
      }
      if (settledDraftSaves.current.has(token)) continue;
      settledDraftSaves.current.add(token);
      settleAcceptedProposal(review.proposal_owner_turn_id, token, null);
      for (const queryKey of [
        ["workflow", review.workflow_permanent_id],
        ["workflows"],
      ]) {
        void queryClient.invalidateQueries({ queryKey });
      }
      onWorkflowPersisted?.(review.workflow_permanent_id);
    }
  }, [
    questionInteractions,
    settleAcceptedProposal,
    onWorkflowPersisted,
    focusTurnRun,
  ]);
  // An account or deletion card is answered on the card alone, so the composer stays a message field.
  const composerQuestion =
    trayQuestion && isPlainQuestion(trayQuestion) ? trayQuestion : undefined;
  const inlineQuestions = questionLayout() === "inline";
  // A question's answer is sent without the pick, so the token waits until the prompt is back.
  const shownComposerSkill = composerQuestion ? null : composerSkill;
  useLayoutEffect(() => {
    const token = composerSkillTokenRef.current;
    if (!token) {
      setComposerSkillIndent(0);
      return;
    }
    // Set on the node, not in state, so a scroll does not re-render the chat.
    token.style.transform = `translateY(${-(textareaRef.current?.scrollTop ?? 0)}px)`;
    const measure = () => setComposerSkillIndent(token.offsetWidth + 4);
    measure();
    if (typeof ResizeObserver === "undefined") return;
    // A font swap, zoom or pane resize after the pick changes the token's width.
    const observer = new ResizeObserver(measure);
    observer.observe(token);
    return () => observer.disconnect();
  }, [shownComposerSkill]);
  const isDeleting = (item: QuestionInteraction | undefined) =>
    Boolean(
      item?.status === "pending" &&
      item.credential_delete_review &&
      (item.credential_delete_review.claimed_at ||
        confirmingDeletion?.interaction_id === item.interaction_id),
    );
  // A confirmed deletion keeps running after a Stop, so every Stop stays blocked even when another card leads the tray.
  const deletingCredentials = questionInteractions.some(isDeleting);
  // A confirm whose response was lost may still have been claimed, so the local guard holds until the server sends
  // this card again (ack, stream frame or a history read that succeeded) and its own claimed_at takes over.
  useEffect(() => {
    if (!confirmingDeletion || isSubmittingQuestion) return;
    const current = questionInteractions.find(
      (item) => item.interaction_id === confirmingDeletion.interaction_id,
    );
    if (current !== confirmingDeletion) setConfirmingDeletion(null);
  }, [confirmingDeletion, isSubmittingQuestion, questionInteractions]);
  stopBlockedByDeletionRef.current = deletingCredentials;
  const setBlockStopBlockedReason = useEmberActionStore(
    (state) => state.setStopBlockedReason,
  );
  useEffect(() => {
    if (!deletingCredentials) return;
    setBlockStopBlockedReason(DELETION_STOP_BLOCKED_REASON);
    return () => setBlockStopBlockedReason(null);
  }, [deletingCredentials, setBlockStopBlockedReason]);
  // Kept after the sign-in is answered, so the card keeps its step and counter until it is sent.
  const [questionCardCredential, setQuestionCardCredential] = useState<{
    interactionId: string;
    frame: EmberCredentialRequiredUpdate;
    first: boolean;
    open: boolean;
    // Bumped when the composer opens the step, so focus follows it into the card.
    focusRequest: number;
  } | null>(null);
  // On the card's sign-in step the composer is not the field of any question.
  const composerOnQuestion = !(
    inlineQuestions &&
    questionCardCredential?.open &&
    questionCardCredential.interactionId === composerQuestion?.interaction_id
  );
  const questionStepper = useQuestionStepper(
    composerQuestion,
    inputValue,
    setInputValue,
    composerOnQuestion,
  );
  const trayPart = composerQuestion?.parts[questionStepper.index];
  // handleSend is memoised and outlives a render; the stepper is rebuilt on every keystroke.
  const questionStepperRef = useRef(questionStepper);
  questionStepperRef.current = questionStepper;
  const [questionTrayCollapsed, setQuestionTrayCollapsed] = useState(false);
  const [questionCardNode, setQuestionCardNode] =
    useState<HTMLDivElement | null>(null);
  const questionCardVisible = useQuestionCardVisible(
    questionCardNode,
    scrollRef,
  );
  const trayQuestionId = composerQuestion?.interaction_id ?? null;
  const [draftQuestionId, setDraftQuestionId] = useState(trayQuestionId);
  answeringQuestionRef.current = trayQuestionId !== null;
  // Adjusts state during render so the composer swaps before it paints, which an effect can't
  // do; setDraftQuestionId must run on every pass through here, or the render never settles.
  if (draftQuestionId !== trayQuestionId) {
    setDraftQuestionId(trayQuestionId);
    setQuestionTrayCollapsed(false);
    if (draftQuestionId === null) setPromptHeldForQuestion(inputValue);
    else if (trayQuestionId === null) setPromptHeldForQuestion("");
    setInputValue(
      draftQuestionId !== null && trayQuestionId === null
        ? promptHeldForQuestion
        : "",
    );
  }
  const demonstrationRecording = demonstrationRecorder.phase === "recording";
  useEffect(() => {
    if (inputValue === "") takenNoteTextRef.current = null;
  }, [inputValue]);
  // The composer text only counts as dictated while it is exactly what speech last wrote.
  const composerIsDictated =
    isSpeechListening &&
    inputValue.trim().length > 0 &&
    inputValue === lastDictatedTextRef.current;
  useEffect(() => {
    if (!demonstrationRecording || !composerIsDictated) return;
    const timer = setTimeout(
      () => void addDemonstrationNoteRef.current(),
      DICTATED_NOTE_PAUSE_MS,
    );
    return () => clearTimeout(timer);
  }, [composerIsDictated, demonstrationRecording, inputValue]);
  useEffect(() => {
    if (!demonstrationRecording || !composerIsDictated) return;
    // What was said before a click in the live browser belongs before the step it records.
    const sendBeforeBrowserClick = (event: PointerEvent) => {
      if (
        event.target instanceof Element &&
        event.target.closest("[data-live-browser]")
      )
        void addDemonstrationNoteRef.current();
    };
    window.addEventListener("pointerdown", sendBeforeBrowserClick, true);
    return () =>
      window.removeEventListener("pointerdown", sendBeforeBrowserClick, true);
  }, [composerIsDictated, demonstrationRecording]);
  const wasDemonstrationRecordingRef = useRef(demonstrationRecording);
  useEffect(() => {
    const wasRecording = wasDemonstrationRecordingRef.current;
    wasDemonstrationRecordingRef.current = demonstrationRecording;
    if (!wasRecording || demonstrationRecording || !isSpeechListening) return;
    // Narration belongs to the recording; cancel drops results still in flight, which would
    // otherwise land in the chat composer after the recording ends.
    cancelSpeech();
    takeSpeechAudioBlob();
    setInputValue("");
  }, [
    cancelSpeech,
    demonstrationRecording,
    isSpeechListening,
    takeSpeechAudioBlob,
  ]);
  const dictatedQuestionIdRef = useRef(trayQuestionId);
  useEffect(() => {
    const previous = dictatedQuestionIdRef.current;
    dictatedQuestionIdRef.current = trayQuestionId;
    if (previous === trayQuestionId || !isSpeechListening) return;
    // Dictation rewrites the text it started from on every result, which would put the
    // swapped-out draft back.
    const settled = inputValue;
    void stopSpeech().then(() => {
      // A later transition already chose the composer's text.
      if (dictatedQuestionIdRef.current === trayQuestionId)
        setInputValue(settled);
    });
  }, [inputValue, isSpeechListening, stopSpeech, trayQuestionId]);

  // What Ember is waiting on the user for, docked above the composer one at a time. A question
  // goes first because the composer answers it; the others wait behind it as "Up next".
  const visibleRecoveredPauseFrames = isLoadingHistory
    ? []
    : recoveredPauseFrames.filter(
        (frame) =>
          emberChatIdOf(frame) === emberChatId &&
          frame.turn_id !== livePauseFrame?.turn_id,
      );
  // The server sends nothing when a pause times out, so expiry is read from the frame itself; a
  // missing or malformed expires_at counts as expired, matching the card's countdown.
  const openPauseFrames = isLoadingHistory
    ? []
    : [
        ...(livePauseFrame &&
        livePauseFrame.turn_id === narrative.turnId &&
        narrative.terminal === null
          ? [livePauseFrame]
          : []),
        ...visibleRecoveredPauseFrames,
      ].filter(
        (frame) =>
          !pauseCardResolutions[frame.resume_token] &&
          Date.parse(frame.expires_at ?? "") > Date.now(),
      );
  const trayPauseFrame = openPauseFrames[0] ?? null;
  const credentialSignInSessionId =
    openPauseFrames.find(
      (frame) =>
        frame.signing_in &&
        // Done hands the browser back before its cookies are read.
        !manualSignIns[frame.resume_token]?.busy &&
        frame.sign_in_browser_session_id === (liveBrowserSessionId ?? null),
    )?.sign_in_browser_session_id ?? null;
  const signingInSessionId = credentialSignInSessionId;
  const setManualSignInSession = useManualSignInStore(
    (state) => state.setBrowserSessionId,
  );
  useEffect(() => {
    setManualSignInSession(signingInSessionId);
  }, [signingInSessionId, setManualSignInSession]);
  // The sign-in happens in the live browser, so a pane showing a past run goes back to it, once per sign-in.
  const signInShownSessionId = useRef<string | null>(null);
  useEffect(() => {
    if (signingInSessionId === signInShownSessionId.current) return;
    signInShownSessionId.current = signingInSessionId;
    if (!signingInSessionId) return;
    const search = liveSearch(location.search);
    if (!new URLSearchParams(search).has("wr")) return;
    navigate(
      {
        pathname: location.pathname,
        search: searchWithoutRun(search),
        hash: location.hash,
      },
      {
        replace: true,
        state: liveLocationState(location.search, location.state),
      },
    );
  }, [
    signingInSessionId,
    navigate,
    location.pathname,
    location.search,
    location.hash,
    location.state,
  ]);
  useEffect(() => () => setManualSignInSession(null), [setManualSignInSession]);
  const nextPauseExpiry = openPauseFrames.length
    ? Math.min(
        ...openPauseFrames.map((frame) => Date.parse(frame.expires_at ?? "")),
      )
    : null;
  const [, setPauseExpiryTick] = useState(0);
  useEffect(() => {
    if (nextPauseExpiry === null) return;
    const timer = window.setTimeout(
      () => setPauseExpiryTick((tick) => tick + 1),
      Math.max(0, nextPauseExpiry - Date.now()) + 1,
    );
    return () => window.clearTimeout(timer);
  }, [nextPauseExpiry]);
  const lastTurnIndex = findLastTurnIndex(messages);
  // Only the tail turn's ask docks; a stranded one further up stays actionable inline.
  const tailTerminalAsk =
    trayPauseFrame || isLoadingHistory || lastTurnIndex < 0
      ? null
      : terminalCredentialAskFor(
          messages[lastTurnIndex]!,
          true,
          credentialResolutions,
          pauseCardResolutions,
          strandedTerminalContinuations,
          lateSavedLogins,
        );
  const trayTerminalAsk =
    tailTerminalAsk && !tailTerminalAsk.resolvedOutcome
      ? tailTerminalAsk
      : null;
  const trayCredentialKey = trayPauseFrame
    ? `pause:${trayPauseFrame.resume_token}`
    : trayTerminalAsk
      ? `terminal:${trayTerminalAsk.turnId}`
      : null;
  const trayAccountChoice = (() => {
    const tail = messages[lastTurnIndex];
    const turnId = tail?.narrative?.turnId ?? null;
    // A pick waiting in the queue already answered it, so the dock steps aside for the inline card.
    if (
      tail?.sender !== "ai" ||
      turnId === null ||
      queuedPrompt?.selectedConnectedAccountId !== undefined
    ) {
      return null;
    }
    const { choices, adjacentMessage } = connectedAccountChoiceStateFor(
      messages,
      lastTurnIndex,
    );
    // A picker with only reconnect links has nothing to choose, so it stays inline.
    return adjacentMessage === undefined &&
      choices.some((choice) => choice.state === "active")
      ? { turnId, choices }
      : null;
  })();
  // The question always leads, so it never needs an "Up next" label.
  const demonstrationSensitiveField =
    demonstrationRecorder.phase === "recording" &&
    (demonstrationRecorder.sensitiveField?.field === "password" ||
      demonstrationRecorder.sensitiveField?.field === "totp")
      ? demonstrationRecorder.sensitiveField
      : null;
  const demonstrationCredentialFrame: CredentialRequiredFrame | null =
    demonstrationSensitiveField
      ? {
          type: "credential_required",
          reason: "assistant_directed",
          login_page_urls: [demonstrationSensitiveField.url],
          message: demonstrationRecorder.canFillCredentials
            ? "Fill this sign-in from a saved login, or type it yourself."
            : "Type this sign-in yourself to keep its value private.",
        }
      : null;
  const demonstrationFileRequest =
    demonstrationRecorder.phase === "recording"
      ? demonstrationRecorder.fileRequest
      : null;
  const restartQuestion = demonstrationRecorder.restartQuestion
    ? restartQuestionFor(demonstrationRecorder.restartQuestion.credential_id)
    : undefined;
  const restartStepper = useQuestionStepper(
    restartQuestion,
    "",
    () => undefined,
  );
  const attentionQueue: {
    kind:
      | EmberAttention
      | "demonstration_restart"
      | "demonstration_credential"
      | "demonstration_file";
    upNext?: string;
  }[] = [];
  if (trayQuestion) {
    attentionQueue.push({ kind: "question" });
  }
  // Inline, a sign-in is a step of the question card in the transcript, so it never docks.
  if (trayCredentialKey && !inlineQuestions) {
    attentionQueue.push({
      kind: "credential",
      upNext: "Ember needs to sign in",
    });
  }
  if (trayAccountChoice) {
    attentionQueue.push({ kind: "account", upNext: "Choose an account" });
  }
  if (restartQuestion) {
    attentionQueue.push({
      kind: "demonstration_restart",
      upNext: "Restart the browser",
    });
  }
  if (demonstrationCredentialFrame) {
    attentionQueue.push({
      kind: "demonstration_credential",
      upNext: "Fill this sign-in",
    });
  }
  if (demonstrationFileRequest) {
    attentionQueue.push({
      kind: "demonstration_file",
      upNext: "Choose a file",
    });
  }
  if (isDemonstrating) {
    attentionQueue.push({
      kind: "demonstration",
      upNext: "Show Ember the task",
    });
  }
  const activeAttention = attentionQueue[0]?.kind ?? null;
  const headerAttention =
    activeAttention === "demonstration_restart"
      ? "question"
      : activeAttention === "demonstration_credential"
        ? "credential"
        : activeAttention === "demonstration_file"
          ? "demonstration"
          : (activeAttention ?? (trayCredentialKey ? "credential" : null));
  // Nothing is said, sent, or asked yet.
  const emptyChat =
    messages.length === 0 &&
    !isLoading &&
    !queuedPrompt &&
    !autoSendMessage &&
    questionInteractions.length === 0 &&
    headerAttention === null &&
    // While the first history load runs, only a new agent is known to have no messages.
    (startupPending && !startupFailed ? isNewAgent : !isLoadingHistory);
  const emptyChatShown = emptyChat && chatOnScreen;
  const emptyChatReportedForRef = useRef<string | null | undefined>(null);
  useEffect(() => {
    if (!emptyChatShown) {
      emptyChatReportedForRef.current = null;
      return;
    }
    // Before the first history load has settled, an old chat may still arrive.
    if (
      startupPending ||
      emptyChatReportedForRef.current === workflowPermanentId
    )
      return;
    emptyChatReportedForRef.current = workflowPermanentId;
    captureEmberEventRef.current(EMBER_EVENTS.emptyChatShown, {
      is_new_agent: isNewAgent,
    });
  }, [emptyChatShown, isNewAgent, startupPending, workflowPermanentId]);
  // The empty chat's Chat card points at the message box: lit until the draft changes or the cursor leaves it.
  const [composerLit, setComposerLit] = useState(false);
  useEffect(() => setComposerLit(false), [emptyChatShown, inputValue]);
  const startChatting = () => {
    captureEmberEvent(EMBER_EVENTS.emptyChatChatClicked, {
      is_new_agent: isNewAgent,
    });
    textareaRef.current?.focus();
    setComposerLit(true);
  };
  // The question card takes in a sign-in raised in its own turn as one more step.
  const inlineCredentialFrame =
    inlineQuestions && trayPauseFrame ? trayPauseFrame : null;
  const credentialInQuestionCard =
    inlineCredentialFrame !== null &&
    composerQuestion?.turn_id === inlineCredentialFrame.turn_id
      ? inlineCredentialFrame
      : null;
  if (
    credentialInQuestionCard &&
    composerQuestion &&
    (questionCardCredential?.frame.resume_token !==
      credentialInQuestionCard.resume_token ||
      questionCardCredential.interactionId !== composerQuestion.interaction_id)
  ) {
    const first =
      (parseUtcIsoMs(credentialInQuestionCard.timestamp) ?? 0) <
      (parseUtcIsoMs(composerQuestion.created_at) ?? 0);
    setQuestionCardCredential({
      interactionId: composerQuestion.interaction_id,
      frame: credentialInQuestionCard,
      first,
      open: first,
      focusRequest: 0,
    });
  }
  // The open card shows this sign-in, live, settled or expired, so it never renders on its own too.
  const heldCredentialToken =
    composerQuestion &&
    questionCardCredential?.interactionId === composerQuestion.interaction_id
      ? questionCardCredential.frame.resume_token
      : null;
  const setQuestionCardCredentialOpen = useCallback(
    (open: boolean) =>
      setQuestionCardCredential((held) => (held ? { ...held, open } : held)),
    [],
  );
  const openQuestionCardCredentialFromComposer = useCallback(
    () =>
      setQuestionCardCredential((held) =>
        held
          ? { ...held, open: true, focusRequest: held.focusRequest + 1 }
          : held,
      ),
    [],
  );
  // Whether the card is showing its sign-in step, and whether one waits after the last question.
  const questionCardCredentialRef = useRef<{
    open: boolean;
    first: boolean;
  } | null>(null);
  // The demonstration is already on screen as the composer strip, so it is never worth an "Up next" row.
  const attentionUpNext =
    attentionQueue[1]?.kind === "demonstration"
      ? null
      : (attentionQueue[1]?.upNext ?? null);
  // Only the open tray replaces its transcript card; queued items stay actionable inline.
  const dockedPauseFrame =
    activeAttention === "credential" ? trayPauseFrame : null;
  const dockedTerminalAsk =
    activeAttention === "credential" ? trayTerminalAsk : null;
  const dockedAccountChoice =
    activeAttention === "account" ? trayAccountChoice : null;
  const dockedDemonstrationCredential =
    activeAttention === "demonstration_credential"
      ? demonstrationCredentialFrame
      : null;
  // Inline, a plain question docks nothing; only its jump bar, while the card is out of view.
  const hasVisibleAttentionTray =
    (activeAttention !== null &&
      activeAttention !== "demonstration" &&
      activeAttention !== "demonstration_restart" &&
      activeAttention !== "demonstration_credential" &&
      activeAttention !== "demonstration_file" &&
      !(
        activeAttention === "question" &&
        inlineQuestions &&
        composerQuestion &&
        questionCardVisible
      )) ||
    (inlineQuestions &&
      !trayQuestion &&
      trayCredentialKey !== null &&
      !questionCardVisible);
  const [collapsedAttentionKey, setCollapsedAttentionKey] = useState<
    string | null
  >(null);
  const attentionTray = (key: string): AttentionTrayPresentation => ({
    collapsed: collapsedAttentionKey === key,
    onCollapsedChange: (collapsed) =>
      setCollapsedAttentionKey(collapsed ? key : null),
    upNext: attentionUpNext,
  });
  useEffect(() => {
    const store = useEmberHeaderStore.getState();
    store.setAttention(headerAttention);
    return () => store.setAttention(null);
  }, [headerAttention]);
  const uploadDroppedAttachments = useCallback(
    (files: FileList) => {
      const droppedFiles = Array.from(files);
      const supportedFiles = droppedFiles.filter(isSupportedAttachment);
      const unsupportedFiles = droppedFiles.filter(
        (file) => !isSupportedAttachment(file),
      );
      const oversizedFiles = supportedFiles.filter(
        (file) => file.size > ATTACHMENT_SIZE_LIMIT_BYTES,
      );
      const uploadableFiles = supportedFiles.filter(
        (file) => file.size <= ATTACHMENT_SIZE_LIMIT_BYTES,
      );
      if (unsupportedFiles.length > 0) {
        toast({
          variant: "destructive",
          title: "Unsupported file type",
          description: `${unsupportedFiles.map((file) => file.name).join(", ")} cannot be attached.`,
        });
      }

      const uploadingCount = pendingAttachmentsRef.current.filter(
        (item) => item.status === "uploading",
      ).length;
      const availableSlots = Math.max(
        0,
        ATTACHMENT_COUNT_LIMIT - attachmentsRef.current.length - uploadingCount,
      );
      if (uploadableFiles.length > availableSlots) {
        toast({
          variant: "destructive",
          title: "Too many files",
          description: `A message can carry up to ${ATTACHMENT_COUNT_LIMIT} files.`,
        });
      }
      oversizedFiles.forEach((file) => void uploadAttachment(file));
      uploadableFiles
        .slice(0, availableSlots)
        .forEach((file) => void uploadAttachment(file));
    },
    [uploadAttachment],
  );

  const handleComposerDragEnter = useCallback(
    (event: React.DragEvent<HTMLDivElement>) => {
      if (!hasFileDragPayload(event.dataTransfer)) return;
      event.preventDefault();
      fileDragDepthRef.current += 1;
      if (!hasPendingQuestion && !isDemonstrating) setIsFileDragging(true);
    },
    [hasPendingQuestion, isDemonstrating],
  );

  const handleComposerDragOver = useCallback(
    (event: React.DragEvent<HTMLDivElement>) => {
      if (!hasFileDragPayload(event.dataTransfer)) return;
      event.preventDefault();
      event.dataTransfer.dropEffect =
        hasPendingQuestion || isDemonstrating ? "none" : "copy";
    },
    [hasPendingQuestion, isDemonstrating],
  );

  const handleComposerDragLeave = useCallback(() => {
    fileDragDepthRef.current = Math.max(0, fileDragDepthRef.current - 1);
    if (fileDragDepthRef.current === 0) setIsFileDragging(false);
  }, []);

  const handleComposerDrop = useCallback(
    (event: React.DragEvent<HTMLDivElement>) => {
      if (!hasFileDragPayload(event.dataTransfer)) return;
      event.preventDefault();
      fileDragDepthRef.current = 0;
      setIsFileDragging(false);
      if (hasPendingQuestion || isDemonstrating) {
        toast({
          title: isDemonstrating
            ? "Finish the demonstration first"
            : "Answer the pending question first",
          description: "You can attach files to your next message afterward.",
        });
        return;
      }
      uploadDroppedAttachments(event.dataTransfer.files);
    },
    [hasPendingQuestion, isDemonstrating, uploadDroppedAttachments],
  );
  useEffect(() => {
    if (!hasPendingQuestion && !isDemonstrating) return;
    fileDragDepthRef.current = 0;
    setIsFileDragging(false);
  }, [hasPendingQuestion, isDemonstrating]);
  useEffect(() => {
    if (!hasPendingQuestion || !emberChatId) return;
    let disposed = false;
    const generation = recoveryGeneration.current;
    const editor = useWorkflowYamlEditorStore.getState().editorOwner;
    const refresh = async () => {
      const answerEpoch = answerEpochRef.current;
      try {
        const client = await getClient(credentialGetter, "sans-api-v1");
        const { data } =
          await readCredentialRecoveryHistory<EmberChatHistoryResponse>(
            client,
            workflowPermanentId,
            {
              params: { ember_chat_id: emberChatId },
            },
          );
        if (
          disposed ||
          answerEpochRef.current !== answerEpoch ||
          !composerMountedRef.current ||
          recoveryGeneration.current !== generation ||
          useWorkflowYamlEditorStore.getState().editorOwner !== editor ||
          (editor && !editor.active)
        )
          return;
        rememberRecoveryCancelTokens(data);
        const interactions = data.question_interactions ?? [];
        setQuestionInteractions(interactions);
        setQuestionCancelToken(data.pending_question_cancel_token ?? null);
        if (
          !interactions.some((item) => item.status === "pending") &&
          !streamingAbortController.current
        ) {
          const resolved = [...interactions]
            .reverse()
            .find((item) => item.status === "resolved");
          if (resolved) {
            startRecoveryPoll(
              emberChatId,
              resolved.turn_id,
              undefined,
              undefined,
              true,
            );
          } else {
            setIsLoading(false);
            inFlightRef.current = false;
          }
        }
      } catch {
        /* A temporary disconnect leaves the saved card intact until reconnect. */
      }
    };
    const timer = setInterval(() => void refresh(), 5000);
    return () => {
      disposed = true;
      clearInterval(timer);
    };
  }, [
    hasPendingQuestion,
    rememberRecoveryCancelTokens,
    emberChatId,
    workflowPermanentId,
    credentialGetter,
    startRecoveryPoll,
  ]);

  const handleSend = useCallback(
    async (
      messageOverride?: string,
      options: SendOptions = {},
    ): Promise<boolean> => {
      const generation = recoveryGeneration.current;
      if (
        !options.queuedMessageId &&
        useWorkflowYamlEditorStore.getState().commitInProgress &&
        refuseMutationDuringYamlCommit()
      )
        return false;
      if (isDemonstrating && productActionRef.current?.action !== "demonstrate")
        return false;
      // A turn started now could stage a proposal the pending Accept then clears, and the
      // setGateFailure below would drop a hold whose write is still unaccounted for.
      // Callers that consume their input first (queue, auto-send, Generate) wait for it instead.
      if (acceptUnresolved) {
        return false;
      }
      const candidate = messageOverride ?? inputValue;
      const pendingQuestion = questionInteractions.find(
        (item) =>
          item.status === "pending" &&
          !item.account_group_review &&
          !item.account_group_cancel &&
          !item.account_group_resume &&
          !item.credential_delete_review &&
          !item.skill_write_review &&
          !item.workflow_copy_review,
      );
      // The composer is the text field for the question on screen, so Enter steps through the
      // tray and the last step sends every part's answer together.
      if (pendingQuestion && messageOverride === undefined) {
        // Same lock as the tray's buttons while an answer is posting.
        if (submittingQuestion.current) return false;
        // On the card's sign-in step the composer edits no question, so Enter leaves it alone.
        const credentialStep = questionCardCredentialRef.current;
        if (credentialStep?.open) return false;
        const stepper = questionStepperRef.current;
        if (stepper.advanceBlocked) return false;
        if (!stepper.isLast) {
          stepper.goTo(stepper.index + 1);
          return false;
        }
        // A sign-in placed after the questions is the card's next step, as its Next button says.
        if (credentialStep && !credentialStep.first) {
          openQuestionCardCredentialFromComposer();
          return false;
        }
        const response = stepper.buildResponse();
        // Resolving the question swaps the composer back to the prompt held for it.
        if (response.answers?.length)
          await handleQuestionAnswer(pendingQuestion, response);
        return false;
      }
      // Only a programmatic send (messageOverride) reaches here; it answers with its own text.
      if (pendingQuestion && candidate !== "") {
        await handleQuestionAnswer(pendingQuestion, { text: candidate });
        return false;
      }
      const isDrain = Boolean(options.queuedMessageId);
      // The tray belongs to the message the user is composing, so only that send may spend it —
      // whether it sends now, queues, or replaces a queued message. A drain carries the queued
      // message's own files, and a programmatic send (Test end-to-end, an account choice, a block
      // regeneration) is not the user's message at all; either taking the tray would attach the
      // user's file to something they did not attach it to.
      const composerSend =
        messageOverride === undefined && options.attachments === undefined;
      let sentAttachments =
        options.attachments ?? (composerSend ? attachments : []);
      const sentSkill =
        options.selectedSkillName ??
        (composerSend ? (pickedSkillRef.current ?? undefined) : undefined);
      // Only failed chips go: an upload can start while dictation finalizes, and that file is for the next message.
      const clearSentTray = () => {
        setPickedSkill(null);
        setAttachments([]);
        setPendingAttachments((prev) =>
          prev.filter((item) => item.status !== "error"),
        );
      };
      if (composerSend && consumedComposerTextRef.current === candidate) {
        return false;
      }
      const incomingOrigin = (): QueuedPromptOrigin =>
        isProductAuthoredAction(productActionRef.current)
          ? "product"
          : options.selectedConnectedAccountId !== undefined ||
              options.idempotencyKey !== undefined ||
              blockBuildTargetLabelRef.current !== null ||
              productActionRef.current !== null
            ? "programmatic"
            : "typed";
      let action = resolveSendAction({
        inFlight: inFlightRef.current || recoveredTurnOwnerRef.current !== null,
        hasQueuedPrompt: Boolean(queuedPromptRef.current),
        requiresLiveBrowser,
        isLiveBrowserReady,
        candidate,
        isDrain,
        skipQueue: Boolean(options.skipQueue),
      });
      if (action === "noop") {
        // Nothing was sent, so the arm must not survive onto whatever the user types next.
        productActionRef.current = null;
        if (
          composerSend &&
          (attachments.length > 0 ||
            pendingAttachments.some((item) => item.status === "uploading"))
        ) {
          toast({
            title: "Add a message",
            description: "Tell Ember what to do with the attached file.",
          });
        } else if (composerSend && pickedSkillRef.current) {
          toast({
            title: "Add a message",
            description: "Tell Ember what to do with the skill you picked.",
          });
        }
        return false;
      }
      if (!workflowPermanentId) {
        productActionRef.current = null;
        toast({
          title: "Missing agent",
          description: "Agent permanent ID is required to chat.",
          variant: "destructive",
        });
        return false;
      }

      if (action === "send" && refuseMutationDuringYamlCommit()) {
        if (!options.queuedMessageId) return false;
        action = "queue_working";
      }

      // Only a composer-sourced send may be refused. A drain — with or without files of its own —
      // has no stake in an upload meant for the next message, and its queued prompt is already
      // cleared, so refusing it would drop that message with nothing left to re-drain.
      if (
        composerSend &&
        pendingAttachments.some((item) => item.status === "uploading")
      ) {
        toast({
          title: "Upload in progress",
          description:
            "Wait for the attachment to finish uploading, then send.",
        });
        return false;
      }
      // A queued message's files return to the tray on edit or discard, so the tray can pass the
      // per-message limit that attaching enforces; refuse before anything leaves it.
      if (composerSend && attachments.length > ATTACHMENT_COUNT_LIMIT) {
        toast({
          title: "Too many files",
          description: `A message can carry up to ${ATTACHMENT_COUNT_LIMIT} files. Remove ${attachments.length - ATTACHMENT_COUNT_LIMIT} to send.`,
        });
        return false;
      }
      const withQueuedFiles = (tray: EmberAttachedFile[]) => {
        const queuedFiles = queuedPromptRef.current?.attachments ?? [];
        const queuedFileIds = new Set(queuedFiles.map((item) => item.file_id));
        return [
          ...queuedFiles,
          ...tray.filter((item) => !queuedFileIds.has(item.file_id)),
        ];
      };
      // Refuse before dictation is finalized below, which consumes the recording.
      if (action === "append_queued" && composerSend) {
        const combinedCount = withQueuedFiles(attachments).length;
        if (combinedCount > ATTACHMENT_COUNT_LIMIT) {
          toast({
            title: "Too many files",
            description: `A message can carry up to ${ATTACHMENT_COUNT_LIMIT} files. Remove ${combinedCount - ATTACHMENT_COUNT_LIMIT} to add these to the queued message.`,
          });
          return false;
        }
      }

      let messageAudioBlob = options.audioBlob ?? null;
      if (!messageAudioBlob && messageOverride === undefined) {
        if (isSpeechListening) {
          messageAudioBlob = await stopSpeech();
        }
        messageAudioBlob = messageAudioBlob ?? takeSpeechAudioBlob();
      }
      // A second Enter pressed while dictation finalized may have queued this text already.
      if (composerSend && consumedComposerTextRef.current === candidate) {
        return false;
      }
      if (composerSend) {
        // The tray stays interactive while dictation finalizes, so a file removed then must not go.
        sentAttachments = attachmentsRef.current;
      }
      // A delete is already on the wire for these, so no send may name them — a drain carries the
      // queued message's own files and would otherwise skip this.
      if (
        sentAttachments.some((attached) =>
          reclaimingFiles.current.has(attached.file_id),
        )
      ) {
        sentAttachments = sentAttachments.filter(
          (attached) => !reclaimingFiles.current.has(attached.file_id),
        );
        toast({
          title: "Attachment removed",
          description:
            "A file attached to this message was deleted, so it was not sent.",
        });
      }

      if (action === "append_queued") {
        const queued = queuedPromptRef.current;
        if (!queued) {
          return false;
        }
        const combinedAttachments = composerSend
          ? withQueuedFiles(sentAttachments)
          : (queued.attachments ?? []);
        if (combinedAttachments.length > ATTACHMENT_COUNT_LIMIT) {
          toast({
            title: "Too many files",
            description: `A message can carry up to ${ATTACHMENT_COUNT_LIMIT} files. Remove ${combinedAttachments.length - ATTACHMENT_COUNT_LIMIT} to add these to the queued message.`,
          });
          return false;
        }
        // Only typed text is added to typed text; anything programmatic replaces as it always has.
        const addsToUserText = composerSend && queued.origin === "typed";
        // Until cleared below, the armed refs are the queued message's, not a composer send's.
        const origin = composerSend ? "typed" : incomingOrigin();
        // New text: the block-build scope and the end-to-end action belonged to the message as it
        // was queued. Carrying the action over would run the whole workflow for real on text the
        // user added to say something else.
        blockBuildTargetLabelRef.current = null;
        productActionRef.current = null;
        const content = addsToUserText
          ? appendQueuedText(queued.content, candidate)
          : candidate;
        updateQueuedPrompt({
          ...queued,
          origin,
          content,
          audioBlob: addsToUserText
            ? (messageAudioBlob ?? queued.audioBlob)
            : messageAudioBlob,
          idempotencyKey: options.idempotencyKey,
          selectedConnectedAccountId: options.selectedConnectedAccountId,
          selectedSkillName: composerSend
            ? (sentSkill ?? queued.selectedSkillName)
            : sentSkill,
          attachments: combinedAttachments,
        });
        if (composerSend) {
          clearSentTray();
          consumedComposerTextRef.current = candidate;
        }
        // Only a Home handoff has a bubble while queued; keep it in step with what will be sent.
        setMessages((prev) =>
          prev.map((message) =>
            message.id === queued.id
              ? {
                  ...message,
                  sender: "user",
                  content,
                  attachedFiles:
                    combinedAttachments.length > 0
                      ? combinedAttachments
                      : undefined,
                }
              : message,
          ),
        );
        if (messageOverride === undefined) {
          setInputValue("");
        }
        return true;
      }

      if (action === "queue_working" || action === "queue_live_browser") {
        const reason: QueuedPromptReason =
          action === "queue_working" ? "working" : "live_browser";
        const queuedId =
          options.queuedMessageId ??
          options.optimisticMessageId ??
          crypto.randomUUID();
        updateQueuedPrompt({
          id: queuedId,
          origin: incomingOrigin(),
          content: candidate,
          reason,
          audioBlob: messageAudioBlob,
          idempotencyKey: options.idempotencyKey,
          selectedConnectedAccountId: options.selectedConnectedAccountId,
          selectedSkillName: sentSkill,
          attachments: sentAttachments,
        });
        if (composerSend) {
          clearSentTray();
        }
        if (composerSend) consumedComposerTextRef.current = candidate;
        // The queued strip above the composer stands in for the message until it is delivered;
        // the send path adds its bubble then.
        if (messageOverride === undefined) {
          setInputValue("");
        }
        return true;
      }

      // Effect-driven sends must leave React's commit before flushing editor state.
      if (options.deferReservation) await Promise.resolve();
      if (
        !composerMountedRef.current ||
        generation !== recoveryGeneration.current
      )
        return false;

      const reservation = reserveEmberTurn("send");
      if (!reservation) return false;
      emberReservation.current = reservation;
      const userMessageId =
        options.queuedMessageId ??
        options.optimisticMessageId ??
        Date.now().toString();
      const sendOwnsTray = composerSend;
      const demonstrationAction =
        productActionRef.current?.action === "demonstrate";
      const userMessage: ChatMessage = {
        id: userMessageId,
        sender: echoSenderForArmedAction(),
        content: candidate,
        demonstrationItems:
          productActionRef.current?.action === "demonstrate"
            ? productActionRef.current.demonstrationItems
            : undefined,
        attachedFiles: sentAttachments.length > 0 ? sentAttachments : undefined,
        skillName: sentSkill,
      };
      if (sendOwnsTray) {
        clearSentTray();
      }
      const registeredAttachments = sentAttachments;
      unpostedSendsRef.current.add(registeredAttachments);

      const cancelToken = crypto.randomUUID();
      pendingCancelToken.current = cancelToken;
      turnChatIdRef.current = null;
      try {
        if (workflowPermanentId)
          sessionStorage.setItem(
            `${REQUEST_CANCEL_TOKEN_KEY_PREFIX}${workflowPermanentId}`,
            cancelToken,
          );
      } catch {
        // Recovery in this mounted editor still retains the request token.
      }
      buildFollowEngaged.current = true;
      lastFollowedLabelRef.current = null;

      pendingMessageId.current = userMessageId;
      // A queued message gets its bubble here, at delivery. Only a Home handoff already has one.
      setMessages((prev) =>
        prev.some((message) => message.id === userMessageId)
          ? prev.map((message) =>
              message.id === userMessageId
                ? {
                    ...message,
                    // Also when the filtered list is empty: the bubble must not keep showing
                    // files the request did not carry.
                    attachedFiles:
                      sentAttachments.length > 0 ? sentAttachments : undefined,
                  }
                : message,
            )
          : [...prev, userMessage],
      );
      const messageContent = candidate;
      let chatIdForRequest = emberChatId;
      if (messageOverride === undefined && !options.queuedMessageId) {
        setInputValue("");
      }
      if (composerSend) consumedComposerTextRef.current = candidate;
      releaseEmberBrowser();
      setIsLoading(true);
      inFlightRef.current = true;
      sendEpoch.current += 1;
      sendEpochRef.current += 1;
      setGateFailure(null);
      setAcceptReceiptAnchor(null);
      // Stamped here, before the awaits below consume messageAudioBlob
      // and blockBuildTargetLabelRef.
      lastTurnRef.current = {
        content: candidate,
        workflowPermanentId,
        hadAudio: messageAudioBlob !== null,
        hadBlockTarget: blockBuildTargetLabelRef.current !== null,
        browserSessionId: liveBrowserSessionId ?? null,
        attachmentIds: sentAttachments.map((attached) => attached.file_id),
        skillName: sentSkill ?? null,
        completedNormally: false,
      };
      // Clear the prior turn's lingering narrative so the instant-ack placeholder's
      // turnId===null gate holds on every send, and the first frame hands off cleanly.
      // Reset the ref too (it lags setNarrative by a passive effect) so a late
      // prior-turn recorded-actions fetch can't rebase onto the stale narrative.
      narrativeRef.current = EMPTY_NARRATIVE;
      setNarrative(EMPTY_NARRATIVE);

      const abortController = new AbortController();
      streamingAbortController.current?.abort();
      streamingAbortController.current = abortController;
      const sendGeneration = recoveryGeneration.current;
      const sendPresentationGeneration = chatPresentationGeneration.current;
      let streamTurnId: string | null = null;
      let requestStarted = false;
      let definitiveRejection = false;
      let submittedSnapshot: TurnSnapshot | null = null;
      // No message holds these files unless the server saved the turn before it was cut off, so they
      // come back to the tray. Once the request went out they are kept if removed; before that, a
      // removal still deletes them.
      const returnPossiblySavedFiles = () => {
        if (streamTurnId !== null || !composerMountedRef.current) {
          return;
        }
        if (requestStarted) {
          for (const attached of sentAttachments) {
            postedFileIds.current.add(attached.file_id);
          }
        }
        returnFilesToTray(sentAttachments);
      };
      let streamChatId: string | null = null;
      let sawTerminalFrame = false;
      let canonicalAtSubmit: WorkflowApiResponse | undefined;
      let submittedSettings: WorkflowSettings | undefined;
      let terminalRecovery: Promise<boolean | undefined> | undefined;
      let sawCredentialPause = false;
      let lastTurnRunId: string | null = null;
      let unconfirmedRetained = false;
      const captureRecovery = (): CanonicalRecovery | null => {
        if (
          !requestStarted ||
          definitiveRejection ||
          sawTerminalFrame ||
          !canonicalAtSubmit
        )
          return null;
        const yaml = useWorkflowYamlEditorStore.getState();
        return {
          workflowPermanentId,
          baseline: canonicalAtSubmit,
          awaitingTurnId: streamTurnId ?? undefined,
          terminalConfirmed: false,
          rollback: submittedSnapshot ?? undefined,
          preservedSettings: submittedSettings,
          waitingForUnlock: false,
          yaml: yaml.active
            ? { draft: yaml.draft, entrySnapshot: yaml.entrySnapshot }
            : null,
          poll: {
            chatId: streamChatId ?? chatIdForRequest,
            turnId: streamTurnId,
            requestId: cancelToken,
            deadline: Date.now() + RECOVERY_POLL_BUDGET_MS,
            ownsTurn: sawCredentialPause,
          },
        };
      };
      captureLiveTurnRecovery.current = captureRecovery;
      const rollbackOrReconcile = (
        entry: TurnSnapshot | null,
        turnId: string | null,
      ) => {
        if (
          !entry ||
          (!entry.hadStagedDraft &&
            !entry.titlePersisted &&
            !entry.workflowPersisted)
        )
          return;
        const pending = createCanonicalRecovery(reservation, {
          baseline: entry.workflowPersisted ? undefined : canonicalAtSubmit,
          awaitingTurnId: turnId ?? undefined,
          terminalConfirmed: entry.workflowPersisted || undefined,
          rollback: entry,
          restoreRollback: true,
          preservedSettings: submittedSettings ?? entry.settings,
          waitingForUnlock: false,
        });
        if (!pending) return;
        terminalRecovery = reconcileCanonicalWorkflow(
          reservation,
          abortController.signal,
        );
      };
      const retainUnconfirmedOutcome = () => {
        if (
          unconfirmedRetained ||
          !requestStarted ||
          definitiveRejection ||
          sawTerminalFrame ||
          !canonicalAtSubmit ||
          recoveryGeneration.current !== sendGeneration ||
          pendingCanonicalRecovery.current
        )
          return;
        if (
          !createCanonicalRecovery(reservation, {
            baseline: canonicalAtSubmit,
            awaitingTurnId: streamTurnId ?? undefined,
            terminalConfirmed: false,
            rollback: submittedSnapshot ?? undefined,
            preservedSettings: submittedSettings,
            waitingForUnlock: false,
          })
        )
          return;
        unconfirmedRetained = true;
        startRecoveryPoll(
          streamChatId ?? emberChatIdRef.current,
          streamTurnId,
          cancelToken,
          reservation,
          sawCredentialPause,
          sendPresentationGeneration,
        );
        if (!abortController.signal.aborted) {
          terminalRecovery = reconcileCanonicalWorkflow(
            reservation,
            abortController.signal,
          );
        }
      };
      const shouldArmRecovery = () =>
        isEmberTurnCurrent(reservation) &&
        requestStarted &&
        !definitiveRejection &&
        (streamTurnId !== null || pendingCanonicalRecovery.current !== null) &&
        recoveryGeneration.current === sendGeneration &&
        (Boolean(pendingCanonicalRecovery.current) || !sawTerminalFrame);
      // An aborted upload cannot change the workflow before chat-post starts,
      // so a new chat need not wait for that upload to release the editor.
      const releaseUnsentReservation = () => {
        if (requestStarted) return;
        finishEmberAcceptance(reservation);
        if (emberReservation.current === reservation)
          emberReservation.current = null;
      };
      abortController.signal.addEventListener(
        "abort",
        releaseUnsentReservation,
        { once: true },
      );
      setStopArmed(false);
      if (stopArmTimer.current !== null) {
        clearTimeout(stopArmTimer.current);
      }
      stopArmTimer.current = setTimeout(() => {
        stopArmTimer.current = null;
        // A queued prompt can drain into a next turn before this fires; only the
        // turn that scheduled it may arm.
        if (streamingAbortController.current !== abortController) return;
        setStopArmed(true);
      }, STOP_ARM_DOUBLE_TAP_MS);

      try {
        const saveData = saveDataGetter.current();
        canonicalAtSubmit = saveData?.workflow;
        const workflowId = saveData?.workflow.workflow_id;
        let workflowYaml = "";
        let editorSettingsDigest: string | null = null;
        let audioArtifactId: string | null = null;

        if (!workflowId) {
          productActionRef.current = null;
          // Nothing was sent, so whichever message these files came with — the composer's or a
          // drained queued one, whose queued prompt is already gone — they return to the tray.
          returnFilesToTray(sentAttachments);
          toast({
            title: "Missing agent",
            description: "Agent ID is required to chat.",
            variant: "destructive",
          });
          return false;
        }

        if (saveData) {
          const { document, snapshot } = buildEmberContext({
            ...saveData,
            definitionVersion: saveData.workflowDefinitionVersion,
          });
          workflowYaml = toBackendYaml(document);
          editorSettingsDigest = withheldEmberSettingsDigest(snapshot);
          submittedSettings = structuredClone(saveData.settings);
          pendingSubmitSettings.current = submittedSettings;

          submittedSnapshot = {
            snapshot: pendingSubmitSnapshot.current,
            settings: submittedSettings,
            reviewBaseline: reviewBaselineFromSaveData(saveData),
            hadStagedDraft: false,
            workflowPersisted: false,
            titlePersisted: false,
          };
        }

        if (messageAudioBlob) {
          try {
            const uploadResponse = await uploadDictationAudio(
              messageAudioBlob,
              reservation,
            );
            chatIdForRequest = emberChatIdOf(uploadResponse);
            audioArtifactId = uploadResponse.audio_artifact_id;
          } catch (error) {
            console.warn("Failed to upload dictation audio:", error);
          }
        }

        const applySavedDraft = (
          saved: WorkflowApiResponse,
          ownerTurnId: string | null,
        ) => {
          // The editor is locked during a turn, so own edits are older than this turn's draft and part of it.
          const editedSinceDraft =
            ownerTurnId !== streamTurnId &&
            useWorkflowTitleStore.getState().emberMetadataEdits[
              workflowPermanentId
            ]?.graphEdited === true;
          const draftWasShown =
            ownerTurnId !== null &&
            turnSnapshots.current.get(ownerTurnId)?.hadStagedDraft === true;
          if (editedSinceDraft && !draftWasShown) return;
          let applied = false;
          // Rendered at once, because the snapshot below reads the canvas of the last render.
          flushSync(() => {
            applied = applyWorkflowUpdate(
              saved,
              {
                persisted: true,
                applied: true,
                fresh: true,
                keepLocalGraph: editedSinceDraft,
              },
              reservation,
              submittedSettings,
            );
          });
          if (!applied) return;
          // A later draft of this turn builds on the saved version, so its Reject returns to that one.
          canonicalAtSubmit = saved;
          if (submittedSnapshot)
            Object.assign(submittedSnapshot, captureTurnSnapshot());
        };

        const handleProcessingUpdate = (payload: EmberProcessingUpdate) => {
          const pendingId = pendingMessageId.current;
          if (!pendingId || !payload.timestamp) {
            return;
          }

          setMessages((prev) =>
            prev.map((message) =>
              message.id === pendingId
                ? { ...message, timestamp: payload.timestamp }
                : message,
            ),
          );
        };

        const handleResponse = (
          response: EmberStreamResponseUpdate,
          responseNarrative?: TurnNarrativeState,
        ) => {
          // Stream completed; a Cancel click after this point should no-op.
          pendingCancelToken.current = null;
          // Turn is terminal — the in-flight pause card (if any) unmounts with
          // the live bubble; drop its now-dead resume_token too.
          setLivePauseFrame(null);
          setLivePauseFrameHistory([]);
          setEmberChatId(emberChatIdOf(response));
          // A run left paused can end the turn with no run_outcome frame.
          const narratedRunId = responseNarrative?.turnFacts?.runId;
          if (narratedRunId) {
            rememberTurnOwnedRun(narratedRunId);
            pendingTurnRunIds.current.add(narratedRunId);
          }
          watchTurnRuns(
            [...pendingTurnRunIds.current].map((runId) => ({
              runId,
              ownerCreatedAt: response.response_time,
              restored: false,
            })),
            false,
          );
          pendingTurnRunIds.current.clear();
          setQuestionCancelToken(null);
          if (response.work_plan) {
            setWorkPlan(response.work_plan);
          }
          const receipts = response.narrative_payload?.questionInteractions as
            | QuestionInteraction[]
            | undefined;
          if (receipts)
            setQuestionInteractions((current) => [
              ...current.filter(
                (item) =>
                  !receipts.some(
                    (receipt) => receipt.interaction_id === item.interaction_id,
                  ),
              ),
              ...receipts,
            ]);

          // freeze the current narrative state into the AI message
          // so per-block cards persist as the user scrolls past this turn.
          // Read via narrativeRef because this callback was closed over at
          // handleSend time (pre-turn_start), so the React state binding is
          // stale here.
          const liveNarrative = responseNarrative ?? narrativeRef.current;
          const hasNarrativePayload =
            response.narrative_payload !== null &&
            typeof response.narrative_payload === "object";
          // A turn that streamed no narrative frames and carries no payload gets
          // no narrative at all: the persisted chat row has none either, so
          // fabricating one here would render this turn differently live than
          // after a reload — and route it past the gate that keys on a turn id.
          const frozenNarrative: TurnNarrativeState | undefined =
            liveNarrative.turnId !== null || hasNarrativePayload
              ? (responseNarrative ??
                applyNarrativeEvent(
                  liveNarrative.turnId !== null
                    ? liveNarrative
                    : EMPTY_NARRATIVE,
                  response,
                ))
              : undefined;

          const aiMessage: ChatMessage = {
            id: Date.now().toString(),
            sender: "ai",
            content: response.message,
            timestamp: response.response_time,
            narrative: frozenNarrative,
          };

          setMessages((prev) => [...prev, aiMessage]);
          const userCancelledThisTurn =
            cancelInFlightController.current === abortController &&
            response.workflow_applied !== true;
          // A genuinely completed continuation keeps its optimistic "connected"
          // receipt; a cancelled one leaves the ref set for the finally to roll
          // back, so a canceled retry doesn't strand a false "Continuing…".
          if (!response.cancelled && !userCancelledThisTurn) {
            pendingTerminalContinuation.current = null;
          }
          // A failed run ends the turn with terminal "response", not "error";
          // an identical re-send after it is a legitimate retry, so it drains.
          const runFailed =
            frozenNarrative !== undefined &&
            notConfirmedOutcome(frozenNarrative) !== null;
          if (
            lastTurnRef.current &&
            !response.cancelled &&
            !userCancelledThisTurn &&
            frozenNarrative?.terminal !== "error" &&
            !runFailed
          ) {
            lastTurnRef.current.completedNormally = true;
          }
          const responseTurnId =
            response.turn_id ?? latestTurnId.current ?? null;
          const responseEntry = responseTurnId
            ? (turnSnapshots.current.get(responseTurnId) ?? submittedSnapshot)
            : submittedSnapshot;
          const preservedSettings =
            submittedSettings ?? responseEntry?.settings;
          if (response.updated_workflow) {
            useWorkflowTitleStore
              .getState()
              .trackEmberMetadata(
                workflowPermanentId,
                `${emberChatIdOf(response)}:${proposalTokenOf(response.proposed_workflow_metadata ?? null) ?? "legacy"}`,
              );
            proposalPreservedSettings.current = {
              workflow: response.updated_workflow,
              settings: preservedSettings,
            };
          }
          if (response.workflow_applied === true) {
            onWorkflowPersisted?.(workflowPermanentId);
            captureEmberEvent(EMBER_EVENTS.proposalAccepted, {
              chat_id: emberChatIdOf(response),
              auto: true,
            });
            if (responseEntry) responseEntry.workflowPersisted = true;
            const newerDraftTurnId =
              response.proposed_workflow_metadata?.owner_turn_id &&
              response.proposed_workflow_metadata.owner_turn_id !==
                responseTurnId
                ? response.proposed_workflow_metadata.owner_turn_id
                : undefined;
            // This turn's auto-commit already moved canonical past any earlier
            // bypassed proposal — drop the stale handle so its gate cannot
            // reapply an outdated draft over what was just committed.
            setProposedWorkflow(null);
            setPendingProposalMetadata(null);
            setPendingProposalRun(null);
            // A newer draft superseded this commit and the row holds it. Its turn stays pending,
            // so a send that beats the read still asks the server to keep it.
            setPendingProposalTurnId(newerDraftTurnId ?? null);
            if (newerDraftTurnId) void resyncProposalFromChatRow();
            const autoApplied =
              response.updated_workflow &&
              shouldAutoApplyWorkflowResponse(response) &&
              applyWorkflowUpdate(
                response.updated_workflow,
                { persisted: true, applied: true, fresh: true },
                reservation,
                preservedSettings,
              );
            if (autoApplied) {
              if (responseEntry) responseEntry.snapshot = null;
            } else {
              const pending = createCanonicalRecovery(reservation, {
                preservedSettings,
                baseline: undefined,
                rollback: responseEntry ?? undefined,
                terminalConfirmed: true,
                waitingForUnlock: true,
                keepProposalTurnId: newerDraftTurnId,
              });
              if (!pending) return;
              const chatId = emberChatIdOf(response);
              if (response.updated_workflow && chatId) {
                const snapshot: EmberAcceptSnapshot & CanonicalRecovery = {
                  ...pending,
                  chatId,
                  acceptChatId: chatId,
                  acceptAttempt: null,
                  terminalConfirmed: true,
                  gateAttempt: {
                    alwaysAccept: false,
                    token: null,
                    wroteNothing: false,
                  },
                  savedWorkflow: response.updated_workflow,
                  savedFromApply: true,
                  savedOwnerTurnId: responseTurnId,
                };
                pendingCanonicalRecovery.current = snapshot;
                useWorkflowYamlEditorStore.setState((state) => ({
                  pendingAccepts: {
                    ...state.pendingAccepts,
                    [workflowPermanentId]: { reservation, snapshot },
                  },
                }));
                setProposedWorkflow(null);
                setPendingProposalMetadata(null);
                setPendingProposalRun(null);
                setPendingProposalTurnId(null);
                setGateFailure({
                  kind: "saved",
                  savedWorkflow: response.updated_workflow,
                  ownerTurnId: responseTurnId,
                  alwaysAccept: false,
                  token: null,
                  wroteNothing: false,
                });
              }
            }
          } else if (response.updated_workflow) {
            setProposedWorkflow(response.updated_workflow);
            setPendingProposalMetadata(
              response.proposed_workflow_metadata ?? null,
            );
            setPendingProposalRun(response.proposed_workflow_run ?? null);
            setPendingProposalTurnId(
              response.proposed_workflow_metadata?.owner_turn_id ??
                responseTurnId,
            );
            if (
              !response.proposed_workflow_run &&
              response.proposed_workflow_metadata?.workflow_run_id
            ) {
              void backfillProposalRunFacts(
                response.proposed_workflow_metadata.owner_turn_id ?? null,
                emberChatIdOf(response),
                response.proposed_workflow_metadata.workflow_run_id,
              );
            }
          } else if (
            (response.cancelled || frozenNarrative?.terminal === "error") &&
            responseEntry &&
            (responseEntry.hadStagedDraft || responseEntry.titlePersisted)
          ) {
            rollbackOrReconcile(responseEntry, responseTurnId);
          } else if (pendingProposalTurnId) {
            // No new draft this turn, but a bypassed proposal is still
            // pending: re-fetch instead of nulling, since the backend (given
            // keep_pending_proposal) may have kept it alive for a late Accept.
            void resyncProposalFromChatRow();
          } else {
            // Informational reply OR proposal pending review. For
            // proposals, the Accept/Reject card is the user's next gate;
            // canvas keeps the staged content until the user acts.
            setProposedWorkflow(response.updated_workflow ?? null);
            setPendingProposalMetadata(
              response.updated_workflow
                ? (response.proposed_workflow_metadata ?? null)
                : null,
            );
            setPendingProposalRun(null);
            setPendingProposalTurnId(null);
          }
        };

        const handleError = (
          payload: EmberStreamErrorUpdate,
          errorNarrative?: TurnNarrativeState,
        ) => {
          pendingCancelToken.current = null;
          // A terminal error carries no credentialPause payload, so the dead
          // frame must be cleared explicitly or its card would stay actionable.
          setLivePauseFrame(null);
          setLivePauseFrameHistory([]);
          const liveNarrative = errorNarrative ?? narrativeRef.current;
          const frozenNarrative: TurnNarrativeState | undefined =
            liveNarrative.turnId !== null
              ? (errorNarrative ?? applyNarrativeEvent(liveNarrative, payload))
              : undefined;
          const errorMessage: ChatMessage = {
            id: Date.now().toString(),
            sender: "ai",
            content: payload.error,
            narrative: frozenNarrative,
          };
          setMessages((prev) => [...prev, errorMessage]);
          // Errors on no-draft turns leave the canvas alone.
          const errorTurnId = payload.turn_id ?? latestTurnId.current ?? null;
          logging.warn("Ember server error frame", {
            workflow_permanent_id: workflowPermanentId,
            chat_id: streamChatId ?? emberChatIdRef.current,
            turn_id: errorTurnId,
            failure_kind: "server",
          });
          captureEmberEvent(EMBER_EVENTS.turnFailed, {
            chat_id: streamChatId ?? emberChatIdRef.current,
            failure_kind: "server",
          });
          const errorEntry = errorTurnId
            ? (turnSnapshots.current.get(errorTurnId) ?? submittedSnapshot)
            : submittedSnapshot;
          if (errorEntry?.hadStagedDraft && errorEntry?.snapshot) {
            rollbackOrReconcile(errorEntry, errorTurnId);
            setProposedWorkflow(null);
            setPendingProposalMetadata(null);
            setPendingProposalRun(null);
            setPendingProposalTurnId(null);
          }
        };

        // Read before the awaits below, and unconditionally: this send owns the action, so a
        // throw on the way out must not leave it armed for whatever the user types next.
        const productAction = productActionRef.current;
        productActionRef.current = null;
        const client = await getSseClient(credentialGetter);
        const targetBlockLabel = blockBuildTargetLabelRef.current;
        blockBuildTargetLabelRef.current = null;
        if (targetBlockLabel != null) {
          blockGenInFlightRef.current = true;
        }
        // Re-stamp from the values actually posted: the awaits above leave a
        // block Generate click room to arm the ref after the entry stamp.
        if (lastTurnRef.current) {
          lastTurnRef.current.hadBlockTarget = targetBlockLabel !== null;
        }
        // Unmount cleanup has already deleted this send's files. Any other abort (New chat, a chat
        // switch) leaves them unposted with no message holding them, so they go back to the tray.
        if (
          !isEmberTurnCurrent(reservation) ||
          abortController.signal.aborted
        ) {
          if (isEmberOwnerCurrent(reservation)) {
            returnFilesToTray(sentAttachments);
          }
          return false;
        }
        unpostedSendsRef.current.delete(registeredAttachments);
        // Leaving the page during the awaits above can have deleted these ids, so the last word on
        // what this request carries is taken here rather than before them.
        const reclaimedSinceSend = sentAttachments.filter((attached) =>
          reclaimingFiles.current.has(attached.file_id),
        );
        if (reclaimedSinceSend.length > 0) {
          sentAttachments = sentAttachments.filter(
            (attached) => !reclaimingFiles.current.has(attached.file_id),
          );
          setMessages((prev) =>
            prev.map((message) =>
              message.id === userMessageId
                ? {
                    ...message,
                    attachedFiles:
                      sentAttachments.length > 0 ? sentAttachments : undefined,
                  }
                : message,
            ),
          );
          toast({
            title: "Attachment removed",
            description:
              "A file attached to this message was deleted, so it was not sent.",
          });
        }
        requestStarted = true;
        captureEmberEvent(EMBER_EVENTS.messageSent, {
          chat_id: chatIdForRequest,
          is_new_chat: !chatIdForRequest,
          has_selected_block: targetBlockLabel !== null,
        });
        for (const attached of sentAttachments) {
          inFlightFileIds.current.add(attached.file_id);
        }
        const credentialRecoveryToken =
          ensureCredentialRecoveryToken(workflowPermanentId);
        await client.postStreaming<EmberSsePayload>(
          `${EMBER_API_PREFIX}/chat-post`,
          {
            workflow_id: workflowId,
            workflow_permanent_id: workflowPermanentId,
            ember_chat_id: chatIdForRequest,
            workflow_run_id: productAction?.workflowRunId ?? workflowRunId,
            browser_session_id: liveBrowserSessionId ?? null,
            message: messageContent,
            selected_connected_account_id:
              options.selectedConnectedAccountId ?? null,
            ...(sentSkill ? { selected_skill_name: sentSkill } : {}),
            audio_artifact_id: audioArtifactId,
            attached_file_ids: sentAttachments.map(
              (attached) => attached.file_id,
            ),
            workflow_yaml: workflowYaml,
            mode: "build",
            doc_editor_enabled: docEditorEnabled,
            editor_settings_digest: editorSettingsDigest,
            preferred_desktop_machine_id: preferredMachineId,
            cancel_token: cancelToken,
            idempotency_key: options.idempotencyKey ?? null,
            target_block_label: targetBlockLabel,
            product_action: productAction?.action ?? null,
            // Names the proposal the review card showed; the server approves the Test only for that one.
            test_proposal_owner_turn_id:
              productAction?.action === "test_end_to_end"
                ? (stagedProposalMetadata.current?.owner_turn_id ?? null)
                : null,
            test_proposal_revision:
              productAction?.action === "test_end_to_end"
                ? (stagedProposalMetadata.current?.revision ?? null)
                : null,
            demonstration_id:
              productAction?.action === "demonstrate"
                ? productAction.demonstrationId
                : null,
            selected_block_label: readSelectedBlockLabel(),
            keep_pending_proposal: Boolean(pendingProposalTurnId),
            supports_credential_pause: true,
            supports_credential_generation: true,
            supports_credential_email_setup: true,
            supports_credential_pause_recovery: Boolean(
              credentialRecoveryToken,
            ),
            credential_recovery_token: credentialRecoveryToken ?? undefined,
            supports_question_tool: true,
            supports_account_question_part: true,
            supports_account_group_card: true,
            supports_single_run_card: true,
            supports_input_group_card: true,
            supports_run_group_resume_card: true,
            supports_credential_delete_card: true,
            supports_skill_write_card: true,
            supports_workflow_copy_card: true,
            supports_connection_card: true,
            supports_next_step_card: true,
            browser_timezone: getLocalTimezone(),
            supports_demonstration_offer:
              Boolean(onRecordTask) &&
              !authoringUnavailableReason &&
              !demonstrationUnavailable,
          } as EmberChatRequest,
          (payload) => {
            if (
              !isEmberTurnCurrent(reservation) ||
              abortController.signal.aborted
            )
              return true;
            // Same identity check the fallback timer makes: a frame buffered from an
            // aborted stream must not arm the turn that replaced it.
            if (streamingAbortController.current === abortController) {
              armStop();
            }
            switch (payload.type) {
              case "question_resolved":
                if (payload.saved_workflow)
                  applySavedDraft(
                    payload.saved_workflow,
                    payload.interaction.account_group_review
                      ?.proposal_owner_turn_id ?? null,
                  );
                setQuestionInteractions((current) =>
                  current.map((item) =>
                    item.interaction_id === payload.interaction.interaction_id
                      ? payload.interaction
                      : item,
                  ),
                );
                setIsLoading(true);
                return false;
              case "question_required":
                setQuestionInteractions((current) => [
                  ...current.filter(
                    (item) =>
                      !payload.interactions.some(
                        (next) => next.interaction_id === item.interaction_id,
                      ),
                  ),
                  ...payload.interactions,
                ]);
                setQuestionCancelToken(payload.cancel_token);
                setEmberChatId(emberChatIdOf(payload));
                setIsLoading(false);
                return false;
              case "processing_update":
                handleProcessingUpdate(payload);
                return false;
              case "condensing":
                return false;
              case "tool_call":
                applyStoredNarrativeEvent(payload);
                focusEmberBrowser(payload.browser_session_id);
                return false;
              case "tool_result":
                applyStoredNarrativeEvent(payload);
                applyRunningBrowserSelection(payload.running_browser);
                if (payload.debug_session_id) {
                  adoptDebugSession(queryClient, workflowPermanentId);
                }
                if (RUN_TOOLS.has(payload.tool_name)) {
                  useStudioBrowserStore.getState().setEmberTestStart(null);
                }
                return false;
              case "narration":
                applyStoredNarrativeEvent(payload);
                return false;
              case "test_browser_starting":
                showEmberTestBrowserStarting();
                return false;
              case "run_started":
                applyStoredNarrativeEvent(payload);
                lastTurnRunId = payload.workflow_run_id ?? lastTurnRunId;
                focusTurnRun(payload.workflow_run_id);
                return false;
              case "block_progress":
                followBuildLabel(payload.block_label);
                applyStoredNarrativeEvent(payload);
                // Earliest frame carrying the run id on a new backend — start
                // the live poll here so rows appear mid-execution.
                startRecordedActionsPoll(payload.workflow_run_id);
                lastTurnRunId = payload.workflow_run_id ?? lastTurnRunId;
                focusTurnRun(payload.workflow_run_id);
                if (
                  payload.workflow_run_id &&
                  useStudioBrowserStore.getState().emberTestStart
                    ?.workflowRunId === payload.workflow_run_id
                ) {
                  useStudioBrowserStore.getState().setEmberTestStart(null);
                }
                return false;
              case "run_outcome":
                applyStoredNarrativeEvent(payload);
                if (payload.workflow_run_id) {
                  rememberTurnOwnedRun(payload.workflow_run_id);
                  pendingTurnRunIds.current.add(payload.workflow_run_id);
                  if (payload.verdict === "evaluating") {
                    // Fallback start against an old backend whose block_progress
                    // carried no run id: this is the first sighting.
                    startRecordedActionsPoll(payload.workflow_run_id);
                    focusTurnRun(payload.workflow_run_id);
                  } else {
                    // Terminal verdict: one convergent fetch, then stop polling.
                    void fetchRecordedActions(payload.workflow_run_id);
                    finalizeRecordedActionsPoll(payload.workflow_run_id);
                    releaseTurnRun(payload.workflow_run_id);
                  }
                }
                return false;
              case "title_update":
                // The title store is shared across workflow swaps in one Workspace, and a
                // stream survives the swap — so a frame from the workflow we left must not
                // name the one we are now looking at.
                if (payload.workflow_permanent_id !== workflowPermanentId) {
                  return false;
                }
                if (submittedSnapshot) submittedSnapshot.titlePersisted = true;
                onWorkflowPersisted?.(workflowPermanentId);
                // Backend already persisted it; reload reads canonical. This only
                // moves the live title bar, and never over a user-chosen name.
                withEmberAcceptance(reservation, () =>
                  useWorkflowTitleStore
                    .getState()
                    .setTitleFromEmberIfDefault(payload.title),
                );
                return false;
              case "credential_required":
                sawCredentialPause = true;
                setLivePauseFrame(payload);
                // A frame sent again (a replayed stream, say) replaces its earlier copy in place.
                setLivePauseFrameHistory((frames) => {
                  const turnFrames = frames.filter(
                    (frame) => frame.turn_id === payload.turn_id,
                  );
                  return turnFrames.some(
                    (frame) => frame.resume_token === payload.resume_token,
                  )
                    ? turnFrames.map((frame) =>
                        frame.resume_token === payload.resume_token
                          ? payload
                          : frame,
                      )
                    : [...turnFrames, payload];
                });
                return false;
              case "credential_pause_resolved": {
                const pause = parseCredentialPause({
                  outcome: payload.outcome,
                  credentialId: payload.credential_id,
                });
                if (!pause || pause.outcome === "declined") return false;
                const resolution: CredentialResolution = {
                  outcome: pause.outcome,
                  credentialId: pause.credentialId ?? undefined,
                  name: payload.name ?? undefined,
                  ...(payload.site_answer
                    ? {
                        siteAnswer: payload.site_answer,
                        siteA: payload.site_a ?? undefined,
                        savedSites: payload.saved_sites ?? undefined,
                        siteB: payload.site_b ?? undefined,
                      }
                    : {}),
                };
                setPauseCardResolutions((prev) =>
                  withCappedResolution(prev, payload.resume_token, {
                    ...prev[payload.resume_token],
                    ...resolution,
                    name: resolution.name ?? prev[payload.resume_token]?.name,
                  }),
                );
                return false;
              }
              case "turn_start": {
                // A new turn can't carry the prior turn's dead resume_token.
                setLivePauseFrame(null);
                setLivePauseFrameHistory([]);
                pendingTurnRunIds.current.clear();
                turnChatIdRef.current =
                  emberChatIdOf(payload) ?? emberChatIdRef.current;
                // Move the pre-submit canvas snapshot into the per-turn
                // map keyed by the BE-assigned turn_id; cap the map so a
                // long-running chat does not retain every turn's snapshot.
                const map = turnSnapshots.current;
                if (submittedSnapshot)
                  map.set(payload.turn_id, submittedSnapshot);
                pendingSubmitSnapshot.current = null;
                pendingSubmitSettings.current = undefined;
                // The pending proposal's snapshot is exempt: Review diffs
                // against it while its draft is still staged on the canvas.
                const pendingTurnId = pendingProposalTurnIdRef.current;
                for (const key of map.keys()) {
                  if (map.size <= MAX_TURN_SNAPSHOTS) break;
                  if (key !== pendingTurnId) map.delete(key);
                }
                latestTurnId.current = payload.turn_id;
                streamTurnId = payload.turn_id;
                // The server has saved these files on the turn. A same-tick duplicate queued behind it
                // shares their ids, so editing that duplicate must not let a removal delete them.
                for (const attached of sentAttachments) {
                  postedFileIds.current.add(attached.file_id);
                }
                // The chat this turn belongs to, read while the server is
                // announcing it. Reading the ref at arming time instead would
                // bind the poll to whatever chat the user switched to since.
                streamChatId = emberChatIdRef.current;
                applyStoredNarrativeEvent(payload, EMPTY_NARRATIVE);
                return false;
              }
              case "design_start":
              case "design_end":
              case "codegen_progress":
              case "screenshot":
                applyStoredNarrativeEvent(payload);
                return false;
              case "steer_delivered": {
                const delivered = new Set(
                  payload.steer_messages.map((item) => item.steer_id),
                );
                takePendingSteers((steer) => delivered.has(steer.steerId));
                applyStoredNarrativeEvent(payload);
                return false;
              }
              case "workflow_draft": {
                // The draft frame summarizes the whole draft; the newest block
                // is the one being worked on.
                followBuildLabel(
                  payload.block_labels[payload.block_labels.length - 1] ?? null,
                );
                // Render the staged workflow on the canvas mid-turn. Only
                // mark the turn as having staged content if applyWorkflowUpdate
                // succeeds — a swallowed update would otherwise trigger a
                // spurious snap-back at terminal.
                if (payload.workflow) {
                  const applied = applyWorkflowUpdate(
                    payload.workflow,
                    {
                      midTurnDraft: true,
                    },
                    reservation,
                    submittedSettings,
                  );
                  if (applied) {
                    if (submittedSnapshot)
                      submittedSnapshot.hadStagedDraft = true;
                    const turnId = latestTurnId.current;
                    if (turnId) {
                      const entry = turnSnapshots.current.get(turnId);
                      if (entry) entry.hadStagedDraft = true;
                    }
                  }
                }
                applyStoredNarrativeEvent(payload);
                return false;
              }
              case "response": {
                const frozenNarrative = applyStoredNarrativeEvent(payload);
                sawTerminalFrame = true;
                handleResponse(payload, frozenNarrative);
                return true;
              }
              case "error": {
                const frozenNarrative = applyStoredNarrativeEvent(payload);
                sawTerminalFrame = true;
                // The stream ends normally on an error frame, so the catch-path restore never runs.
                if (streamTurnId === null) {
                  returnFilesToTray(sentAttachments);
                }
                handleError(payload, frozenNarrative);
                return true;
              }
              default:
                return false;
            }
          },
          { signal: abortController.signal },
        );
        // The streaming client resolves rather than throws on abort, so New chat, a chat switch, or
        // Stop before turn_start ends here, not in the catch.
        if (abortController.signal.aborted) {
          returnPossiblySavedFiles();
        }
      } catch (error) {
        const emberIsOff = getErrorCode(error) === EMBER_OFF_CODE;
        if (emberIsOff) {
          // No message will ever carry these files, so they must not stay stored.
          for (const attached of sentAttachments) {
            if (postedFileIds.current.has(attached.file_id)) continue;
            reclaimingFiles.current.set(attached.file_id, attached);
            void deleteUnsentAttachment(attached);
          }
        }
        if (!isEmberTurnCurrent(reservation)) return false;
        // A stream severed before turn_start may still have been saved by the server. An error frame
        // before turn_start is definitive and leaves the files deletable.
        if (abortController.signal.aborted) {
          returnPossiblySavedFiles();
          return false;
        }
        definitiveRejection =
          streamTurnId === null &&
          error instanceof Error &&
          "status" in error &&
          typeof error.status === "number" &&
          ([400, 401, 403, 404, 405, 413, 415, 422, 429].includes(
            error.status,
          ) ||
            (error.status === 409 && demonstrationAction));
        if (!emberIsOff) returnPossiblySavedFiles();
        console.error("Failed to send message:", error);
        logEmberRequestFailure(
          "send_stream",
          error,
          streamChatId ?? emberChatIdRef.current,
        );
        retainUnconfirmedOutcome();
        const recovering = shouldArmRecovery();
        if (recovering) failedStreamTimes.set(cancelToken, Date.now());
        const { error_type, http_status } = getEmberFailureLogFields(error);
        captureEmberEvent(EMBER_EVENTS.turnFailed, {
          chat_id: streamChatId ?? emberChatIdRef.current,
          failure_kind: "client_stream",
          error_type,
          http_status,
          turn_started: streamTurnId !== null,
          recovery_armed: recovering,
          page_hidden: document.visibilityState === "hidden",
          online: navigator.onLine,
        });
        if (
          !definitiveRejection &&
          options.idempotencyKey !== undefined &&
          emberChatId
        ) {
          toast({
            title: "Checking account selection",
            description: RECOVERY_IN_PROGRESS_MESSAGE,
            variant: "destructive",
          });
          await loadChatInPlace(emberChatId);
        } else {
          const errorMessage: ChatMessage = {
            id: Date.now().toString(),
            sender: "ai",
            content: recovering
              ? RECOVERY_IN_PROGRESS_MESSAGE
              : definitiveRejection && error instanceof Error
                ? error.message
                : SEND_FAILED_MESSAGE,
            recoveryTurnId: recovering
              ? (streamTurnId ?? cancelToken)
              : undefined,
          };
          setMessages((prev) => [...prev, errorMessage]);
        }
        // A thrown stream never emits a terminal narrative event, so clear the
        // bubble or its Working/elapsed indicator would tick forever.
        setNarrative(EMPTY_NARRATIVE);
        setLivePauseFrame(null);
        setLivePauseFrameHistory([]);
        return false;
      } finally {
        retainUnconfirmedOutcome();
        await terminalRecovery;
        if (
          captureLiveTurnRecovery.current === captureRecovery &&
          (!requestStarted ||
            sawTerminalFrame ||
            pendingCanonicalRecovery.current)
        )
          captureLiveTurnRecovery.current = null;
        abortController.signal.removeEventListener(
          "abort",
          releaseUnsentReservation,
        );
        if (requestStarted) {
          for (const attached of sentAttachments) {
            inFlightFileIds.current.delete(attached.file_id);
          }
        }
        unpostedSendsRef.current.delete(registeredAttachments);
        // A turn can change schedules or triggers through Ember's tools and still end in an error or abort.
        void queryClient.invalidateQueries({
          queryKey: ["workflowSchedules", workflowPermanentId],
        });
        void queryClient.invalidateQueries({ queryKey: ["eventTriggers"] });
        const current = isEmberOwnerCurrent(reservation);
        const undelivered = takePendingSteers(
          (steer) => steer.cancelToken === cancelToken,
        );
        const armRecovery = shouldArmRecovery();
        const retainReservation =
          armRecovery && pendingCanonicalRecovery.current !== null;
        if (!retainReservation) {
          finishEmberAcceptance(reservation);
          if (emberReservation.current === reservation)
            emberReservation.current = null;
        }
        if (current) {
          if (streamingAbortController.current === abortController) {
            streamingAbortController.current = null;
            inFlightRef.current = false;
          }
          if (cancelInFlightController.current === abortController) {
            cancelInFlightController.current = null;
          }
          if (cancelSafetyTimer.current !== null) {
            clearTimeout(cancelSafetyTimer.current);
            cancelSafetyTimer.current = null;
          }
          if (stopArmTimer.current !== null) {
            clearTimeout(stopArmTimer.current);
            stopArmTimer.current = null;
          }
          setStopArmed(false);
          pendingMessageId.current = null;
          pendingCancelToken.current = null;
          // Backstop: roll back a continuation that didn't genuinely complete —
          // an error/thrown path already did, but a cancel or abort reaches only
          // here. A no-op once a genuine success cleared the ref above.
          rollbackPendingTerminalContinuation();
          // Steers this turn never received. A severed stream may still deliver them server-side,
          // so those go back to the composer rather than out again on their own.
          if (armRecovery) restoreSteersToComposer(undelivered);
          else requeueSteers(undelivered);
          setIsLoading(false);
          // Backstop: a turn that ends without a terminal run_outcome (thrown
          // stream) would otherwise leave a live poll running past the run.
          stopAllRecordedActionsPolls();
          // A turn cancelled while a fresh browser was becoming the Studio browser ends without its tool result.
          adoptDebugSession(queryClient, workflowPermanentId);
          if (docked && lastTurnRunId) void adoptTestBrowser(lastTurnRunId);
          buildFollowEngaged.current = false;
          if (armRecovery) {
            startRecoveryPoll(
              streamChatId ?? chatIdForRequest,
              streamTurnId,
              cancelToken,
              retainReservation ? reservation : undefined,
              sawCredentialPause,
              sendPresentationGeneration,
            );
          }
        }
      }
      return true;
    },
    [
      acceptUnresolved,
      applyStoredNarrativeEvent,
      demonstrationUnavailable,
      takePendingSteers,
      requeueSteers,
      restoreSteersToComposer,
      captureEmberEvent,
      captureTurnSnapshot,
      createCanonicalRecovery,
      onWorkflowPersisted,
      onRecordTask,
      authoringUnavailableReason,
      docEditorEnabled,
      preferredMachineId,
      reserveEmberTurn,
      isEmberTurnCurrent,
      isEmberOwnerCurrent,
      applyWorkflowUpdate,
      reconcileCanonicalWorkflow,
      armStop,
      isDemonstrating,
      backfillProposalRunFacts,
      credentialGetter,
      fetchRecordedActions,
      finalizeRecordedActionsPoll,
      attachments,
      pendingAttachments,
      focusTurnRun,
      focusEmberBrowser,
      adoptTestBrowser,
      docked,
      showEmberTestBrowserStarting,
      releaseEmberBrowser,
      releaseTurnRun,
      followBuildLabel,
      inputValue,
      questionInteractions,
      handleQuestionAnswer,
      openQuestionCardCredentialFromComposer,
      isSpeechListening,
      isLiveBrowserReady,
      liveBrowserSessionId,
      loadChatInPlace,
      logEmberRequestFailure,
      logging,
      pendingProposalTurnId,
      rememberTurnOwnedRun,
      watchTurnRuns,
      startRecordedActionsPoll,
      stopAllRecordedActionsPolls,
      requiresLiveBrowser,
      resyncProposalFromChatRow,
      deleteUnsentAttachment,
      returnFilesToTray,
      rollbackPendingTerminalContinuation,
      setPendingProposalMetadata,
      startRecoveryPoll,
      stopSpeech,
      takeSpeechAudioBlob,
      updateQueuedPrompt,
      uploadDictationAudio,
      emberChatId,
      workflowPermanentId,
      workflowRunId,
    ],
  );
  useEffect(() => {
    handleSendRef.current = handleSend;
  }, [handleSend]);

  const handleTestEndToEnd = useCallback(() => {
    productActionRef.current = { action: "test_end_to_end" };
    void handleSend(TEST_END_TO_END_PROMPT);
  }, [handleSend]);

  // A ref, because openPane's identity moves with the URL: as a dependency it
  // would re-register the launcher on every navigation.
  const panesRef = useRef({ openPane, setOpenPanes, resolveLivePanes });
  panesRef.current = { openPane, setOpenPanes, resolveLivePanes };
  const deferredDemonstrationTimer = useRef<ReturnType<
    typeof setTimeout
  > | null>(null);
  const latestStartDemonstration = useRef<
    (options?: StartDemonstrationOptions) => void
  >(() => {});
  // A start deferred for one agent or browser never fires against the next.
  useEffect(
    () => () => {
      if (deferredDemonstrationTimer.current !== null)
        clearTimeout(deferredDemonstrationTimer.current);
      deferredDemonstrationTimer.current = null;
    },
    [liveBrowserSessionId, workflowPermanentId],
  );
  const recordMacOnStartRef = useRef(false);
  const handleStartDemonstration = useCallback(
    (options: StartDemonstrationOptions = {}) => {
      if (deferredDemonstrationTimer.current !== null) {
        clearTimeout(deferredDemonstrationTimer.current);
        deferredDemonstrationTimer.current = null;
      }
      if (!liveBrowserSessionId) return;
      if (isDemonstrating || demonstrationUnavailable || runOwnsBrowser) {
        noteDemonstrationStartFailed();
        return;
      }
      if (hasPendingQuestion) {
        toast({ title: "Answer Ember's question first" });
        noteDemonstrationStartFailed();
        return;
      }
      // These refs flip before the launcher's render-state gate catches up, so a start can land
      // mid-turn; it polls (refs don't re-render) and starts once Copilot is idle.
      if (
        historyLoadedForRef.current !== workflowPermanentId ||
        inFlightRef.current ||
        queuedPromptRef.current ||
        recoveredTurnOwnerRef.current
      ) {
        // A new or switched chat abandons the start instead of carrying it into another conversation.
        const navEpoch = chatNavEpochRef.current;
        deferredDemonstrationTimer.current = setTimeout(() => {
          deferredDemonstrationTimer.current = null;
          if (chatNavEpochRef.current === navEpoch)
            latestStartDemonstration.current(options);
          else noteDemonstrationStartFailed();
        }, DEFERRED_DEMONSTRATION_POLL_MS);
        return;
      }
      const { insertion, keepEditor = false } = options;
      void stopSpeech();
      // The Edit layout leaves the Browser pane closed, so a demonstration would
      // otherwise record into a browser the user cannot see or drive. Editor
      // steps aside for the browser and returns when the recording ends.
      // Ember holds Done and Discard, so it opens too.
      const panes = panesRef.current;
      // showPane keeps one pending request, so the Browser opens last to be the one a folded Doc layout expands.
      if (!panes.resolveLivePanes().includes("ember")) panes.openPane("ember");
      // Recording the computer shows other apps, so the Browser stays as it is and Editor needn't make room for it.
      if (!recordMacOnStartRef.current) {
        panes.openPane("browser");
        const live = panes.resolveLivePanes();
        if (live.includes("editor") && !keepEditor) {
          editorHiddenForDemonstrationRef.current = true;
          panes.setOpenPanes(live.filter((id) => id !== "editor"));
        }
      }
      const messageId = `demonstration-${crypto.randomUUID()}`;
      demonstrationMessageIdRef.current = messageId;
      // Done replaces this instruction with the sent message.
      setMessages((prev) => [
        ...prev,
        demonstrationStartMessage(messageId, demonstratesComputer),
      ]);
      startRecording({ insertion, computer: recordMacOnStartRef.current });
    },
    [
      demonstratesComputer,
      demonstrationUnavailable,
      hasPendingQuestion,
      isDemonstrating,
      liveBrowserSessionId,
      runOwnsBrowser,
      startRecording,
      stopSpeech,
      workflowPermanentId,
    ],
  );
  latestStartDemonstration.current = handleStartDemonstration;
  // In the desktop app a demonstration first asks Browser (Skyvern Chrome on this Mac) or Computer (any app).
  const [movingDemonstrationBrowser, setMovingDemonstrationBrowser] =
    useState(false);
  const [demonstrationModeChoice, setDemonstrationModeChoice] = useState<{
    options: StartDemonstrationOptions;
    failed: boolean;
  } | null>(null);
  // A start waiting for the editor's browser to move; it fires once that browser is the live one.
  const [startOnBrowser, setStartOnBrowser] = useState<{
    options: StartDemonstrationOptions;
    browserSessionId: string;
  } | null>(null);
  const requestStartDemonstration = useCallback(
    (options: StartDemonstrationOptions = {}) => {
      recordMacOnStartRef.current = false;
      if (!demonstratesComputer) {
        handleStartDemonstration(options);
        return;
      }
      setDemonstrationModeChoice({ options, failed: false });
    },
    [demonstratesComputer, handleStartDemonstration],
  );
  const chooseDemonstrationMode = (mode: DemonstrationMode | "cloud") => {
    if (
      !demonstrationModeChoice ||
      movingDemonstrationBrowser ||
      startOnBrowser
    )
      return;
    const { options } = demonstrationModeChoice;
    const debugMachineId =
      queryClient.getQueryData<DebugSessionApiResponse>([
        "debugSession",
        workflowPermanentId,
      ])?.desktop_machine_id ?? null;
    const moveTo =
      mode === "cloud"
        ? null
        : mode === "browser" &&
            thisMacId &&
            !options.keepBrowser &&
            debugMachineId !== thisMacId
          ? thisMacId
          : undefined;
    if (moveTo === undefined) {
      recordMacOnStartRef.current = mode === "computer";
      setDemonstrationModeChoice(null);
      handleStartDemonstration(options);
      return;
    }
    if (!workflowPermanentId) return;
    const debugSessionKey = ["debugSession", workflowPermanentId];
    setMovingDemonstrationBrowser(true);
    (async () => {
      if (moveTo === null) {
        await queryClient.refetchQueries({
          queryKey: debugSessionKey,
          exact: true,
        });
        const current =
          queryClient.getQueryData<DebugSessionApiResponse>(debugSessionKey);
        // A refused move leaves the cloud browser open: start on it instead of replacing it.
        if (
          current &&
          !current.desktop_machine_id &&
          current.browser_session_id === liveBrowserSessionId
        ) {
          return current;
        }
      }
      return moveDebugBrowser(
        credentialGetter,
        queryClient,
        workflowPermanentId,
        moveTo,
      );
    })()
      .then((session) => {
        setStartOnBrowser({
          options,
          browserSessionId: session.browser_session_id,
        });
      })
      .catch(() => setDemonstrationModeChoice({ options, failed: true }))
      .finally(() => setMovingDemonstrationBrowser(false));
  };
  const cancelDemonstrationMode = () => {
    if (movingDemonstrationBrowser) return;
    setStartOnBrowser(null);
    setDemonstrationModeChoice(null);
    noteDemonstrationStartFailed();
  };
  useEffect(() => {
    if (
      !startOnBrowser ||
      liveBrowserSessionId !== startOnBrowser.browserSessionId
    )
      return;
    setStartOnBrowser(null);
    setDemonstrationModeChoice(null);
    latestStartDemonstration.current(startOnBrowser.options);
  }, [liveBrowserSessionId, startOnBrowser]);
  useEffect(() => {
    if (!startOnBrowser || !workflowPermanentId) return;
    const debugSessionKey = ["debugSession", workflowPermanentId];
    const dropIfSuperseded = () => {
      const current =
        queryClient.getQueryData<DebugSessionApiResponse>(debugSessionKey);
      if (
        current &&
        current.browser_session_id !== startOnBrowser.browserSessionId
      ) {
        setStartOnBrowser(null);
        setDemonstrationModeChoice(null);
        noteDemonstrationStartFailed();
      }
    };
    dropIfSuperseded();
    return queryClient.getQueryCache().subscribe((event) => {
      if (event.query.queryHash === hashKey(debugSessionKey)) {
        dropIfSuperseded();
      }
    });
  }, [startOnBrowser, workflowPermanentId]);
  useEffect(() => {
    if (!startOnBrowser || !browserStartFailure) return;
    setStartOnBrowser(null);
    setDemonstrationModeChoice({
      options: startOnBrowser.options,
      failed: true,
    });
  }, [browserStartFailure, startOnBrowser]);
  const {
    phase: demonstrationPhase,
    macAvailable: demonstrationMacAvailable,
    setRecordMac: setDemonstrationRecordsMac,
  } = demonstrationRecorder;
  useEffect(() => {
    if (recordMacOnStartRef.current && demonstrationPhase === "recording") {
      recordMacOnStartRef.current = false;
      if (demonstrationMacAvailable) setDemonstrationRecordsMac(true);
      else {
        toast({ title: "Could not record this Mac" });
        panesRef.current.openPane("browser");
      }
    }
  }, [
    demonstrationMacAvailable,
    demonstrationPhase,
    setDemonstrationRecordsMac,
  ]);
  const setStartDemonstration = useRecordingLauncherStore(
    (state) => state.setStartDemonstration,
  );
  useEffect(() => {
    setStartDemonstration(
      liveBrowserSessionId &&
        historyLoadedForRef.current === workflowPermanentId &&
        !hasPendingQuestion &&
        !isLoading &&
        !isLoadingHistory &&
        !queuedPrompt &&
        !isDemonstrating &&
        !demonstrationUnavailable &&
        !runOwnsBrowser &&
        !startOnBrowser
        ? requestStartDemonstration
        : null,
      demonstrationUnavailableReason,
    );
    return () => setStartDemonstration(null);
  }, [
    requestStartDemonstration,
    startOnBrowser,
    hasPendingQuestion,
    isLoading,
    isLoadingHistory,
    liveBrowserSessionId,
    queuedPrompt,
    isDemonstrating,
    demonstrationUnavailable,
    demonstrationUnavailableReason,
    runOwnsBrowser,
    setStartDemonstration,
    workflowPermanentId,
  ]);
  // An answer to a pending question is sent through the question flow, which carries no files, so
  // the composer offers no attachment then.
  const attachDisabledReason = isDemonstrating
    ? demonstrationRecorder.phase === "recording"
      ? "Use Done before attaching a file"
      : "Use Build before attaching a file"
    : hasPendingQuestion
      ? "Answer the pending question before attaching a file"
      : null;
  const stageComposerAttachment = useCallback(
    (file: File, draft: string) => {
      onRequestOpen?.();
      void uploadAttachment(file);
      if (!isSpeechListening)
        setInputValue((current) => (current.trim() ? current : draft));
      if (isOpen && textareaRef.current) textareaRef.current.focus();
      else focusComposerWhenShownRef.current = true;
    },
    [isOpen, isSpeechListening, onRequestOpen, uploadAttachment],
  );
  useEffect(() => {
    if (!isOpen || !focusComposerWhenShownRef.current || !textareaRef.current)
      return;
    focusComposerWhenShownRef.current = false;
    textareaRef.current.focus();
  }, [isOpen]);
  const setStageAttachment = useEmberActionStore(
    (state) => state.setStageAttachment,
  );
  useEffect(() => {
    setStageAttachment(
      attachDisabledReason === null ? stageComposerAttachment : null,
    );
    return () => setStageAttachment(null);
  }, [attachDisabledReason, setStageAttachment, stageComposerAttachment]);

  const handleConnectedAccountChoice = useCallback(
    (turnId: string, connectionId: string) => {
      // `handleSend` drops the send when the fence is up, and it does so AFTER this latch would
      // be taken - which greys the picker out for the turn without sending anything.
      if (
        hasPendingQuestion ||
        acceptUnresolved ||
        connectedAccountChoiceLatch.current !== null
      ) {
        return;
      }
      // Build this before taking the latch so an unavailable UUID API cannot
      // leave the picker permanently disabled in a dev or embedded context.
      const idempotencyKey = `connected-account:${turnId}:${connectionId}:${crypto.randomUUID()}`;
      connectedAccountChoiceLatch.current = turnId;
      setConnectedAccountChoicePendingTurnId(turnId);
      void handleSend(connectionId, {
        selectedConnectedAccountId: connectionId,
        // A fresh explicit click is a fresh attempt. Transport retries retain
        // this request body, while a recovered interrupted turn gets a new key.
        idempotencyKey,
      }).finally(() => {
        if (connectedAccountChoiceLatch.current === turnId) {
          connectedAccountChoiceLatch.current = null;
          setConnectedAccountChoicePendingTurnId(null);
        }
      });
    },
    [handleSend, hasPendingQuestion, acceptUnresolved],
  );

  // A code block's "Generate" button asks the Ember to (re)build that one block
  // from its goal. Force build + code mode, then fire the send on the next tick.
  const pendingBlockBuild = useEmberActionStore((state) => state.pendingBuild);
  const clearPendingBlockBuild = useEmberActionStore(
    (state) => state.clearPendingBuild,
  );
  const finishBlockGenerating = useEmberActionStore(
    (state) => state.finishGenerating,
  );
  const blockCancelNonce = useEmberActionStore((state) => state.cancelNonce);
  const blockBuildMessageRef = useRef<string | null>(null);
  const [blockBuildArmNonce, setBlockBuildArmNonce] = useState(0);

  useEffect(() => {
    if (!pendingBlockBuild) {
      return;
    }
    blockBuildMessageRef.current = pendingBlockBuild.applyingGoalChange
      ? `Update "${pendingBlockBuild.blockLabel}" to match its new Goal: ${pendingBlockBuild.prompt}`
      : `Rebuild the "${pendingBlockBuild.blockLabel}" code block so it accomplishes ` +
        `this goal, and update its code and steps accordingly: ${pendingBlockBuild.prompt}`;
    blockBuildTargetLabelRef.current = pendingBlockBuild.blockLabel;
    setBlockBuildArmNonce((nonce) => nonce + 1);
    clearPendingBlockBuild();
  }, [pendingBlockBuild, clearPendingBlockBuild]);

  useEffect(() => {
    if (blockBuildArmNonce === 0 || blockBuildMessageRef.current === null) {
      return;
    }
    if (acceptUnresolved) {
      return;
    }
    const message = blockBuildMessageRef.current;
    blockBuildMessageRef.current = null;
    // A prompt is already queued, so this send no-ops. Disarm the block target
    // (else the queued drain inherits it) and clear the stuck generating state.
    if (queuedPromptRef.current) {
      blockBuildTargetLabelRef.current = null;
      finishBlockGenerating();
      return;
    }
    void handleSend(message, { deferReservation: true }).then((result) => {
      if (result !== false) return;
      blockBuildTargetLabelRef.current = null;
      finishBlockGenerating();
    });
  }, [blockBuildArmNonce, acceptUnresolved, handleSend, finishBlockGenerating]);

  // The build state is global and only a mounted chat finishes a build, so one left running here
  // would hold every later Apply in the queue behind it.
  useEffect(
    () => () =>
      useEmberActionStore.setState({
        pendingBuild: null,
        generatingBlockLabel: null,
        queuedBuilds: [],
      }),
    [],
  );

  const blockGenLoadingRef = useRef(isLoading);
  useEffect(() => {
    if (
      blockGenLoadingRef.current &&
      !isLoading &&
      blockGenInFlightRef.current
    ) {
      blockGenInFlightRef.current = false;
      finishBlockGenerating();
    }
    blockGenLoadingRef.current = isLoading;
  }, [isLoading, finishBlockGenerating]);

  const blockCancelNonceRef = useRef(blockCancelNonce);
  useEffect(() => {
    if (blockCancelNonce !== blockCancelNonceRef.current) {
      blockCancelNonceRef.current = blockCancelNonce;
      const queued = queuedPromptRef.current;
      // A queued block build hasn't streamed yet, so cancelSend would no-op and
      // let it drain later. Drop it (and its bubble), leaving any unrelated
      // in-flight turn untouched.
      if (queued && blockBuildTargetLabelRef.current != null) {
        blockBuildTargetLabelRef.current = null;
        updateQueuedPrompt(null);
        setMessages((prev) =>
          prev.filter((message) => message.id !== queued.id),
        );
        return;
      }
      void cancelSend("stop_button", { requireArmed: false });
    }
  }, [blockCancelNonce, cancelSend, updateQueuedPrompt]);

  const handleKeyPress = (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
    // Escape and Enter both mean something to an IME mid-composition: dismissing a
    // conversion candidate and committing one. React's synthetic event does not carry
    // isComposing, so the native one is what can be asked.
    if (e.nativeEvent.isComposing) {
      return;
    }
    if (skillPicker.onKeyDown(e)) return;
    // The token sits before the text, so Backspace at the very start takes it out.
    if (
      e.key === "Backspace" &&
      shownComposerSkill &&
      e.currentTarget.selectionStart === 0 &&
      e.currentTarget.selectionEnd === 0
    ) {
      e.preventDefault();
      setPickedSkill(null);
      return;
    }
    if (e.key === "Escape" && queuedPrompt) {
      e.preventDefault();
      e.stopPropagation();
      if (!composerQuestion && !deletingCredentials)
        restoreQueuedPromptToComposer();
      return;
    }
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      if (isDemonstrating) void addDemonstrationNote();
      else handleSend();
    }
  };

  useEffect(() => {
    if (
      !queuedPrompt ||
      // The drained send's store writes force a sync render before this drain's own
      // clear commits, so state can still hold a prompt the ref already released.
      queuedPromptRef.current !== queuedPrompt ||
      hasPendingQuestion ||
      queueDrainLocked ||
      acceptUnresolved
    ) {
      return;
    }
    // isLoading (reactive state) is the in-flight signal here so the effect
    // re-runs when a turn ends; handleSend uses the synchronous ref instead.
    const lastTurn = lastTurnRef.current;
    const drainAction = resolveDrainAction({
      queuedReason: queuedPrompt.reason,
      inFlight: isLoading || recoveredTurnOwnerRef.current !== null,
      hasLiveBrowserSession: Boolean(liveBrowserSessionId),
      hasWorkflowPermanentId: Boolean(workflowPermanentId),
      queuedContent: queuedPrompt.content,
      turnOpeningContent: lastTurn?.content ?? null,
      turnCompletedNormally: lastTurn?.completedNormally ?? false,
      turnWorkflowMatches:
        lastTurn?.workflowPermanentId === workflowPermanentId,
      turnRequestMatches:
        lastTurn?.hadAudio === false &&
        lastTurn?.hadBlockTarget === false &&
        lastTurn?.browserSessionId === (liveBrowserSessionId ?? null) &&
        (queuedPrompt.audioBlob ?? null) === null &&
        sameFileIds(
          lastTurn?.attachmentIds,
          (queuedPrompt.attachments ?? []).map((attached) => attached.file_id),
        ) &&
        queuedPrompt.selectedConnectedAccountId === undefined &&
        lastTurn?.skillName === (queuedPrompt.selectedSkillName ?? null) &&
        blockBuildTargetLabelRef.current === null,
    });
    if (drainAction === "wait") {
      return;
    }

    if (drainAction === "drop_duplicate") {
      const dropped = queuedPrompt;
      updateQueuedPrompt(null);
      setMessages((prev) =>
        prev.filter((message) => message.id !== dropped.id),
      );
      return;
    }

    const promptToSend = queuedPrompt;
    // Clear before re-entering handleSend so a 'send' resolution leaves no
    // stale queued prompt for the effect to re-drain in a loop. A working
    // prompt that still needs the browser re-queues under the same id and
    // drains via the live_browser path once the session arrives.
    updateQueuedPrompt(null);
    handleSend(promptToSend.content, {
      deferReservation: true,
      queuedMessageId: promptToSend.id,
      skipQueue: drainAction === "drain_skip_queue",
      audioBlob: promptToSend.audioBlob,
      idempotencyKey: promptToSend.idempotencyKey,
      selectedConnectedAccountId: promptToSend.selectedConnectedAccountId,
      selectedSkillName: promptToSend.selectedSkillName,
      attachments: promptToSend.attachments,
    }).catch((error) => {
      console.error("Queued send failed:", error);
      logEmberRequestFailure("queued_send", error);
    });
  }, [
    acceptUnresolved,
    handleSend,
    hasPendingQuestion,
    isLoading,
    liveBrowserSessionId,
    queueDrainLocked,
    queuedPrompt,
    updateQueuedPrompt,
    workflowPermanentId,
    logEmberRequestFailure,
  ]);

  useEffect(() => {
    if (!autoSendMessage || hasAutoSentRef.current) {
      return;
    }
    if (
      isLoadingHistory ||
      isLoading ||
      !workflowPermanentId ||
      queuedPrompt ||
      workflowMutationLocked ||
      acceptUnresolved
    ) {
      return;
    }
    // Synchronous gate: isLoadingHistory state is stale in this effect's
    // closure when both effects run in the same commit.
    if (historyLoadedForRef.current !== workflowPermanentId) {
      return;
    }
    const saveData = getSaveData();
    if (
      !saveData?.workflow.workflow_id ||
      saveData.workflow.workflow_permanent_id !== workflowPermanentId
    ) {
      return;
    }
    // Trip the guard before any await so the 5s timeout cannot toast over
    // an in-flight send. handleSend internally routes to the queue when the
    // live browser isn't ready yet.
    hasAutoSentRef.current = true;
    onInitialMessageConsumedRef.current?.();
    if (initialAction) {
      productActionRef.current = {
        action: "diagnose_run",
        workflowRunId: initialAction.workflowRunId,
      };
    }
    handleSend(autoSendMessage, {
      deferReservation: true,
      ...(!initialAction
        ? {
            optimisticMessageId: initialHandoffMessageId,
            attachments: initialAttachments,
          }
        : initialAttachments && initialAttachments.length > 0
          ? { attachments: initialAttachments }
          : {}),
    }).catch((error) => {
      console.error("Auto-send failed:", error);
      logEmberRequestFailure("auto_send", error);
    });
  }, [
    handleSend,
    autoSendMessage,
    initialAttachments,
    initialAction,
    initialHandoffMessageId,
    acceptUnresolved,
    isLoading,
    isLoadingHistory,
    queuedPrompt,
    getSaveData,
    workflowPermanentId,
    workflowMutationLocked,
    logEmberRequestFailure,
  ]);

  useEffect(() => {
    if (!autoSendMessage || initialAction || hasAutoSentRef.current) {
      return;
    }
    if (
      isLoadingHistory ||
      isLoading ||
      acceptUnresolved ||
      isWaitingForLiveBrowser ||
      workflowMutationLocked ||
      queuedPrompt
    ) {
      return;
    }
    const saveData = getSaveData();
    if (!saveData?.workflow.workflow_id) {
      return;
    }
    const timer = window.setTimeout(() => {
      if (hasAutoSentRef.current) return;
      hasAutoSentRef.current = true;
      onInitialMessageConsumedRef.current?.();
      toast({
        title: "Could not auto-send message",
        description: initialAction
          ? "Ember was not ready in time — click Fix with Ember again."
          : "Ember was not ready in time — please retype your prompt.",
        variant: "destructive",
      });
      logEmberRequestFailure(
        "auto_send",
        new Error("Ember auto-send timed out"),
      );
    }, AUTO_SEND_TIMEOUT_MS);
    return () => {
      window.clearTimeout(timer);
    };
  }, [
    autoSendMessage,
    initialAction,
    acceptUnresolved,
    isLoadingHistory,
    isLoading,
    isWaitingForLiveBrowser,
    queuedPrompt,
    getSaveData,
    workflowMutationLocked,
    logEmberRequestFailure,
  ]);

  const handleMouseDown = (e: React.MouseEvent) => {
    setIsDragging(true);
    setDragStart({
      x: e.clientX - position.x,
      y: e.clientY - position.y,
    });
  };

  const handleResizeMouseDown = (
    e: React.MouseEvent,
    direction: "n" | "s" | "e" | "w" | "se" | "sw" | "ne" | "nw",
  ) => {
    e.preventDefault();
    e.stopPropagation();
    setIsResizing(true);
    setResizeDirection(direction);
    setResizeStart({
      x: e.clientX,
      y: e.clientY,
      width: size.width,
      height: size.height,
      posX: position.x,
      posY: position.y,
    });
  };

  useEffect(() => {
    const handleMouseMove = (e: MouseEvent) => {
      if (isDragging) {
        setPosition({
          x: e.clientX - dragStart.x,
          y: e.clientY - dragStart.y,
        });
      }
      if (isResizing) {
        const deltaX = e.clientX - resizeStart.x;
        const deltaY = e.clientY - resizeStart.y;

        let newWidth = resizeStart.width;
        let newHeight = resizeStart.height;
        let newX = resizeStart.posX;
        let newY = resizeStart.posY;

        // Corners
        if (resizeDirection === "se") {
          // Southeast: resize from bottom-right
          newWidth = Math.max(MIN_WINDOW_WIDTH, resizeStart.width + deltaX);
          newHeight = Math.max(MIN_WINDOW_HEIGHT, resizeStart.height + deltaY);
        } else if (resizeDirection === "sw") {
          // Southwest: resize from bottom-left
          newWidth = Math.max(MIN_WINDOW_WIDTH, resizeStart.width - deltaX);
          newHeight = Math.max(MIN_WINDOW_HEIGHT, resizeStart.height + deltaY);
          if (resizeStart.width - deltaX >= MIN_WINDOW_WIDTH) {
            newX = resizeStart.posX + deltaX;
          }
        } else if (resizeDirection === "ne") {
          // Northeast: resize from top-right
          newWidth = Math.max(MIN_WINDOW_WIDTH, resizeStart.width + deltaX);
          newHeight = Math.max(MIN_WINDOW_HEIGHT, resizeStart.height - deltaY);
          if (resizeStart.height - deltaY >= MIN_WINDOW_HEIGHT) {
            newY = resizeStart.posY + deltaY;
          }
        } else if (resizeDirection === "nw") {
          // Northwest: resize from top-left
          newWidth = Math.max(MIN_WINDOW_WIDTH, resizeStart.width - deltaX);
          newHeight = Math.max(MIN_WINDOW_HEIGHT, resizeStart.height - deltaY);
          if (resizeStart.width - deltaX >= MIN_WINDOW_WIDTH) {
            newX = resizeStart.posX + deltaX;
          }
          if (resizeStart.height - deltaY >= MIN_WINDOW_HEIGHT) {
            newY = resizeStart.posY + deltaY;
          }
        }
        // Edges
        else if (resizeDirection === "n") {
          // North: resize from top
          newHeight = Math.max(MIN_WINDOW_HEIGHT, resizeStart.height - deltaY);
          if (resizeStart.height - deltaY >= MIN_WINDOW_HEIGHT) {
            newY = resizeStart.posY + deltaY;
          }
        } else if (resizeDirection === "s") {
          // South: resize from bottom
          newHeight = Math.max(MIN_WINDOW_HEIGHT, resizeStart.height + deltaY);
        } else if (resizeDirection === "e") {
          // East: resize from right
          newWidth = Math.max(MIN_WINDOW_WIDTH, resizeStart.width + deltaX);
        } else if (resizeDirection === "w") {
          // West: resize from left
          newWidth = Math.max(MIN_WINDOW_WIDTH, resizeStart.width - deltaX);
          if (resizeStart.width - deltaX >= MIN_WINDOW_WIDTH) {
            newX = resizeStart.posX + deltaX;
          }
        }

        setSize({
          width: newWidth,
          height: newHeight,
        });
        setPosition({
          x: newX,
          y: newY,
        });
      }
    };

    const handleMouseUp = () => {
      setIsDragging(false);
      setIsResizing(false);
    };

    if (isDragging || isResizing) {
      document.addEventListener("mousemove", handleMouseMove);
      document.addEventListener("mouseup", handleMouseUp);
    }

    return () => {
      document.removeEventListener("mousemove", handleMouseMove);
      document.removeEventListener("mouseup", handleMouseUp);
    };
  }, [isDragging, dragStart, isResizing, resizeStart, resizeDirection]);

  // Handle window resize to keep chat window within viewport
  useEffect(() => {
    const handleResize = () => {
      setPosition((prev) =>
        constrainPosition(prev.x, prev.y, size.width, size.height),
      );
    };

    window.addEventListener("resize", handleResize);
    return () => window.removeEventListener("resize", handleResize);
  }, [size]);

  // Recalculate position when chat opens to align with button (only first time)
  useLayoutEffect(() => {
    if (isOpen && buttonRef?.current && !hasInitializedPosition.current) {
      const newPosition = calculateDefaultPosition(
        size.width,
        size.height,
        buttonRef,
      );
      setPosition(newPosition);
      hasInitializedPosition.current = true;
    }
  }, [isOpen, buttonRef, size.width, size.height]);

  // Thumbs stay visible only on the newest assistant turn; older turns, rated or not,
  // reveal them on hover so a long chat does not fill with controls.
  const latestRatableIndex = useMemo(() => {
    for (let i = messages.length - 1; i >= 0; i--) {
      const candidate = messages[i];
      if (candidate?.sender === "ai" && !candidate.kind) {
        return i;
      }
    }
    return -1;
  }, [messages]);

  // Each turn's closing plan, so a revision renders in the turn that wrote it and the one it
  // replaced stays where it was, folded.
  const turnPlans = useMemo(() => {
    const plans = messages.map((message) =>
      message.sender === "ai" ? (message.narrative?.workPlan ?? null) : null,
    );
    // A turn saved without its plan gets the chat's current one when it holds the newest
    // successful set_work_plan call on record. A newer turn with no saved steps, or with steps
    // trimmed at the cap, may have made it, so the search stops there and the plan keeps its
    // chat-level card.
    // An empty chat plan still searches: a turn whose newest call cleared the plan owns that.
    for (let i = messages.length - 1; i >= 0; i--) {
      const message = messages[i]!;
      if (plans[i]) break;
      // Synthetic rows (run lifecycle, status notices) are not turns.
      if (message.sender !== "ai" || message.kind !== undefined) continue;
      if (!message.narrative) break;
      const planCall = [
        ...message.narrative.designActivity,
        ...message.narrative.blocks.flatMap((block) => block.activity),
      ]
        .filter(
          (entry) =>
            entry.kind === "tool_result" &&
            entry.toolName === "set_work_plan" &&
            entry.success === true,
        )
        .pop();
      const toolCallId = planCall && toolCallIdOf(planCall);
      if (toolCallId) {
        plans[i] = { toolCallId, items: workPlan };
        break;
      }
      if (activityMayBeTrimmed(message.narrative)) break;
    }
    return plans;
  }, [messages, workPlan]);
  const liveTurnPlan =
    narrative.turnId !== null && narrative.terminal === null
      ? (narrative.workPlan ?? null)
      : null;
  let lastTurnPlanIndex = -1;
  turnPlans.forEach((plan, index) => {
    if (plan) lastTurnPlanIndex = index;
  });
  const planBefore = (index: number): string[] | null => {
    for (let i = index - 1; i >= 0; i--) {
      const plan = turnPlans[i];
      if (plan) return plan.items;
    }
    return null;
  };

  const pauseCredentialCard = (
    frame: EmberCredentialRequiredUpdate,
    tray?: AttentionTrayPresentation,
    step?: CredentialStepPresentation,
  ) => (
    <CredentialCard
      key={frame.resume_token}
      frame={liveFrameToCardFrame(
        dismissedFrameQuestions[frame.resume_token]
          ? { ...frame, site_question: null }
          : frame,
      )}
      mode="inline-pause"
      reloadKey={credentialsReloadKey}
      resolvedOutcome={pauseCardResolutions[frame.resume_token]}
      onUpdateCredential={(credential) =>
        openCredentialModal(frame, frame.turn_id, false, credential)
      }
      onCheckEmailSetup={() => checkEmailSetup(frame)}
      // A picked credential (id + name from the fetched list) answers through the typed resume
      // POST, which origin-binds; the Add-credential CTA (no id) opens the modal.
      onConnect={(credentialId, name) =>
        credentialId
          ? void respondToCredentialPause(
              frame,
              "connected",
              credentialId,
              name,
            )
          : openCredentialModal(frame, frame.turn_id)
      }
      onSkip={() => void respondToCredentialPause(frame, "skip")}
      onGenerate={() => void respondToCredentialPause(frame, "generate")}
      siteQuestion={siteQuestions[frame.resume_token]?.question}
      siteAnswerPending={Boolean(siteQuestions[frame.resume_token]?.pending)}
      onSiteAnswer={(answer) => {
        const question =
          siteQuestions[frame.resume_token]?.question ??
          (dismissedFrameQuestions[frame.resume_token]
            ? null
            : frame.site_question);
        if (!question) return;
        void respondToCredentialPause(
          frame,
          "connected",
          question.credential_id,
          question.name,
          answer,
          question,
        );
      }}
      onDismissSiteQuestion={() => {
        setSiteQuestions((prev) => {
          const next = { ...prev };
          delete next[frame.resume_token];
          return next;
        });
        setDismissedFrameQuestions((prev) => ({
          ...prev,
          [frame.resume_token]: true,
        }));
      }}
      signIn={
        frame.sign_in_browser_session_id &&
        frame.sign_in_browser_session_id === liveBrowserSessionId
          ? {
              busy: Boolean(manualSignIns[frame.resume_token]?.busy),
              notFoundHost: manualSignIns[frame.resume_token]?.notFoundHost,
              saveFailed: Boolean(
                manualSignIns[frame.resume_token]?.saveFailed,
              ),
              onStart: () => void startManualSignIn(frame),
              onDone: () => void finishManualSignIn(frame),
            }
          : undefined
      }
      oneTimeCode={
        frame.sign_in_browser_session_id &&
        frame.sign_in_browser_session_id === liveBrowserSessionId
          ? {
              busy: Boolean(oneTimeCodes[frame.resume_token]?.busy),
              failed: oneTimeCodes[frame.resume_token]?.failed,
              onSubmit: (code: string) => submitOneTimeCode(frame, code),
            }
          : undefined
      }
      tray={tray}
      step={step}
    />
  );
  const terminalCredentialCard = (
    ask: TerminalCredentialAsk,
    tray?: AttentionTrayPresentation,
    step?: CredentialStepPresentation,
  ) => (
    <CredentialCard
      frame={ask.frame}
      mode="terminal"
      reloadKey={credentialsReloadKey}
      resolvedOutcome={ask.resolvedOutcome}
      continued={Boolean(ask.localResolution?.continued)}
      // A picked credential (id + name from the fetched list) auto-continues by id; the
      // Add-credential CTA (no id) opens the modal instead. A stranded ask (its prior continue
      // failed) may continue too, though it is no longer the tail.
      onConnect={(credentialId, name) =>
        credentialId
          ? continueAfterTerminalConnect(
              ask.turnId,
              credentialId,
              name ?? ask.localResolution?.name,
              ask.canContinue,
            )
          : openCredentialModal(null, ask.turnId, ask.canContinue)
      }
      onSkip={() => resolveTerminalCredential(ask.turnId, "skip")}
      tray={tray}
      step={step}
    />
  );
  // Inline, an unanswered sign-in is the question card's single step when no question shares it.
  const inlineCredentialCard = (
    key: string,
    render: (step: CredentialStepPresentation) => ReactNode,
  ) => (
    <CredentialQuestionCard
      key={key}
      credential={{ render }}
      cardRef={
        key === trayCredentialKey && !composerQuestion
          ? setQuestionCardNode
          : undefined
      }
    />
  );
  const pauseOutcome = (frame: EmberCredentialRequiredUpdate) => {
    const resolution = pauseCardResolutions[frame.resume_token];
    return resolution
      ? resolvedCredentialCopy(liveFrameToCardFrame(frame), resolution)
      : null;
  };
  const accountChoiceBusy = (turnId: string) =>
    isLoading ||
    hasPendingQuestion ||
    acceptUnresolved ||
    connectedAccountChoicePendingTurnId === turnId;

  // The live turn places its plan and its credential card exactly where the finished turn will, so
  // nothing moves when the turn ends.
  const liveAnchored: AnchoredTurnItem[] = [];
  if (liveTurnPlan) {
    liveAnchored.push({
      key: `plan-${liveTurnPlan.toolCallId}`,
      toolCallId: liveTurnPlan.toolCallId,
      node: (
        <WorkPlanCard
          items={liveTurnPlan.items}
          previous={planBefore(messages.length)}
        />
      ),
    });
  }
  // Inline, the live turn's sign-ins trail the turn instead, as its questions do.
  const liveCredentialOutcomes: TrailingCredentialOutcome[] = [];
  const livePendingCredentials: ReactNode[] = [];
  if (!isLoadingHistory && inlineQuestions) {
    for (const frame of [
      ...livePauseFrameHistory.filter(
        (earlier) => earlier.resume_token !== livePauseFrame?.resume_token,
      ),
      ...(livePauseFrame ? [livePauseFrame] : []),
    ]) {
      if (frame.turn_id !== narrative.turnId) continue;
      const outcome = pauseOutcome(frame);
      if (outcome)
        liveCredentialOutcomes.push({
          outcome,
          held:
            frame.resume_token === questionCardCredential?.frame.resume_token,
        });
      else if (frame.resume_token !== heldCredentialToken)
        livePendingCredentials.push(
          inlineCredentialCard(`pause:${frame.resume_token}`, (step) =>
            pauseCredentialCard(frame, undefined, step),
          ),
        );
    }
  }
  if (!isLoadingHistory && !inlineQuestions) {
    for (const frame of livePauseFrameHistory) {
      if (
        frame.turn_id !== narrative.turnId ||
        frame.resume_token === livePauseFrame?.resume_token
      ) {
        continue;
      }
      liveAnchored.push({
        key: `credential-${frame.resume_token}`,
        toolCallId: credentialAnchorToolCallId(
          narrative,
          frame.anchor_tool_call_id,
        ),
        node: pauseCredentialCard(frame),
      });
    }
  }
  if (
    !isLoadingHistory &&
    !inlineQuestions &&
    livePauseFrame &&
    livePauseFrame.turn_id === narrative.turnId
  ) {
    liveAnchored.push({
      key: "credential",
      toolCallId: credentialAnchorToolCallId(
        narrative,
        livePauseFrame.anchor_tool_call_id,
      ),
      node:
        dockedPauseFrame?.resume_token === livePauseFrame.resume_token ? (
          <CredentialAskMarker
            key={livePauseFrame.resume_token}
            message={livePauseFrame.message}
          />
        ) : (
          pauseCredentialCard(livePauseFrame)
        ),
    });
  }

  const autoBoundReceiptIndexes = useMemo(
    () =>
      selectAutoBoundReceiptIndexes(
        messages.map(
          (message) => autoBoundReceiptFor(message)?.credentialId ?? null,
        ),
      ),
    [messages],
  );

  // Stoppable between the turn's first streamed frame and its terminal one; isLoading
  // alone is true from send. Issuing a cancel clears the token, so isStopping holds it.
  const turnObservablyRunning =
    isStopping ||
    (isLoading &&
      ((canonicalRecoveryInFlight.current &&
        streamingAbortController.current !== null) ||
        (stopArmed &&
          narrative.terminal === null &&
          pendingCancelToken.current !== null) ||
        (Boolean(followedTurn?.cancelToken) && narrative.terminal === null)));
  // A render-phase write would let a discarded pass latch, and a passive effect
  // would leave Stop painted armed while cancelSend still reads false.
  useLayoutEffect(() => {
    turnObservablyRunningRef.current = turnObservablyRunning;
  }, [turnObservablyRunning]);

  // A turn followed from history shows as a live one, so only the states that need a choice keep the banner.
  const showRecoveryBanner =
    recoveryControls &&
    (!followedTurn ||
      recoveryControls.conflict ||
      recoveryControls.cancelling ||
      recoveryControls.reload);
  const recoveryBanner = showRecoveryBanner ? (
    <div
      role={outstandingAccept ? "status" : "alert"}
      className="space-y-2 rounded-md border p-3 text-sm"
    >
      <p>
        {recoveryControls.conflict
          ? "The saved workflow changed while you had local edits. Choose which changes to keep."
          : recoveryControls.cancelling
            ? "Cancelling the Ember turn. Checking for saved changes before restoring your draft."
            : recoveryControls.reload
              ? "Could not confirm whether Ember saved changes. Save is blocked. Retry or reload the saved workflow to check again."
              : "Ember is checking for saved changes. Your draft is retained. Reject requests cancellation; changes already saved will be kept."}
      </p>
      <div className="flex gap-2">
        {recoveryControls.conflict ? (
          <>
            <Button
              variant="outline"
              size="sm"
              onClick={recoveryControls.conflict.keep}
            >
              Keep my edits
            </Button>
            <Button
              variant="outline"
              size="sm"
              onClick={recoveryControls.conflict.discard}
            >
              Apply and discard my edits
            </Button>
          </>
        ) : (
          <>
            <Button
              variant="outline"
              size="sm"
              onClick={() => {
                if (startupFailed) setStartupRetry((value) => value + 1);
                recoveryControls.retry();
              }}
            >
              Retry
            </Button>
            {recoveryControls.reload ? (
              <Button
                variant="outline"
                size="sm"
                onClick={recoveryControls.reload}
              >
                Reload
              </Button>
            ) : null}
            {!outstandingAccept ? (
              <TooltipProvider>
                <ControlTooltip
                  content={
                    deletingCredentials
                      ? DELETION_STOP_BLOCKED_REASON
                      : "Cancel the Ember turn"
                  }
                  blocked={deletingCredentials}
                >
                  <Button
                    variant="outline"
                    size="sm"
                    disabled={deletingCredentials}
                    onClick={recoveryControls.reject}
                  >
                    Reject
                  </Button>
                </ControlTooltip>
              </TooltipProvider>
            ) : null}
          </>
        )}
      </div>
    </div>
  ) : null;
  // Mid-turn Accept would be clobbered by the in-flight turn's terminal restore, so the gate waits
  // for idle. Another writer's claim holds the workflow, and an Accept now would only be refused.
  const gateIdleAndUnclaimed =
    !isLoading && !isLoadingHistory && !unattributedClaim;
  // A different question from the one above, asked from its own subject: Accept, Reject and Test
  // write over a staged proposal, so they need one in hand, they wait out an Accept whose outcome
  // is unresolved, and they stay dark in the gates that may not write at all.
  const gateActionable =
    Boolean(proposedWorkflow) &&
    gateIdleAndUnclaimed &&
    !isAccepting &&
    gateFailureAllowsAction(gateFailureKind);
  const turningOffThisChat =
    emberChatId !== null && (turningOffCounts.get(emberChatId) ?? 0) > 0;
  // Only the two accepts wait for Turn off; Review and Reject write no auto_accept.
  const gateAcceptsEnabled = !turningOffThisChat;
  // The Doc view shows the pending proposal with the review its owning turn recorded.
  const docProposalOwnerIndex = pendingProposalTurnId
    ? findLastIndexOfTurn(messages, pendingProposalTurnId)
    : -1;
  const docProposalTurn =
    docProposalOwnerIndex >= 0
      ? messages[docProposalOwnerIndex]?.narrative
      : undefined;
  const docProposalReview = docProposalTurn?.review ?? null;
  const docProposalTested =
    getPendingReviewGateVerdict(
      docProposalTurn,
      proposedWorkflow,
      pendingProposalMetadata,
    ) === "tested";
  const docProposalBaseline = proposedWorkflow
    ? getReviewBaseline(resolvePendingProposalTurnId())
    : null;
  const settleFromOutsideRef = useRef(settleProposalFromOutside);
  settleFromOutsideRef.current = settleProposalFromOutside;
  useEffect(() => {
    // Published whenever the Doc editor is on, not only while the Doc is shown, so the save guard
    // still sees a staged proposal after the person switches to Visual or YAML.
    if (!proposedWorkflow || !docEditorEnabled) return;
    const { setProposal } = useEmberProposalStore.getState();
    setProposal({
      proposed: proposedWorkflow,
      baseline: docProposalBaseline,
      review: docProposalReview,
      tested: docProposalTested,
      actionable: gateActionable,
      acceptable: gateActionable && gateAcceptsEnabled,
      decide: settleFromOutsideRef.current(proposedWorkflow),
    });
    return () => setProposal(null);
  }, [
    docEditorEnabled,
    proposedWorkflow,
    pendingProposalMetadata,
    docProposalBaseline,
    docProposalReview,
    docProposalTested,
    gateActionable,
    gateAcceptsEnabled,
  ]);
  if (!isOpen || (docked && !portalTarget)) {
    return recoveryBanner
      ? createPortal(
          <div className="fixed bottom-4 right-4 z-[100] max-w-md rounded-lg border border-border bg-background shadow-lg">
            {recoveryBanner}
          </div>,
          document.body,
        )
      : null;
  }

  const browserStatusText = browserFailure
    ? BROWSER_START_FAILURE_MESSAGES[browserFailure.kind]
    : isWaitingForLiveBrowser
      ? inDesktopApp()
        ? "Ember is starting. Your next send will wait until it's ready."
        : "Live browser is starting. Your next send will wait until it connects."
      : null;
  const inputStatusText = isSpeechListening
    ? browserStatusText
      ? `Listening… · ${browserStatusText}`
      : "Listening…"
    : browserStatusText;
  // The composer is the text field for the pending question, so while one is pending it says so
  // rather than inviting a new request.
  const latestTurnIsAsk = composerQuestion !== undefined;
  // A bypassed proposal's gate stays attached to its owning turn (not
  // necessarily the last message) so a chip can jump back to it.
  const gateOwnerTurnId =
    gateFailure?.kind === "saved"
      ? gateFailure.ownerTurnId
      : pendingProposalTurnId;
  const gateOwnerIndex = gateOwnerTurnId
    ? findLastIndexOfTurn(messages, gateOwnerTurnId)
    : -1;
  const gateIndex = gateOwnerIndex >= 0 ? gateOwnerIndex : lastTurnIndex;
  let latestTurnCause: string | null = null;
  for (
    let index = messages.length - 1;
    index >= Math.max(gateOwnerIndex, 0);
    index -= 1
  ) {
    const narrative = messages[index]?.narrative;
    if (narrative?.turnId) {
      latestTurnCause = narrative.turnFacts?.terminalCause ?? null;
      break;
    }
  }
  const gateOwnerMessage = messages[gateIndex];
  const gateOwnerNarrative = gateOwnerMessage?.narrative;
  const gateOwnerRendersInline = Boolean(
    gateOwnerMessage &&
    gateOwnerMessage.sender === "ai" &&
    gateOwnerMessage.kind !== "run_lifecycle" &&
    gateOwnerMessage.kind !== "status_notice" &&
    !(
      gateOwnerNarrative &&
      !(
        shouldShowDiffCard(gateOwnerNarrative) ||
        (gateOwnerNarrative.turnId !== null &&
          gateOwnerNarrative.turnId === pendingProposalTurnId)
      )
    ),
  );
  // Is there anything for the gate to show? A staged proposal, or one of the three gates that
  // outlive one - `saved`, `recover`, `changed` - keyed on the gate rather than on how the subject
  // became null.
  const gateHasSubject =
    Boolean(proposedWorkflow) ||
    (Boolean(outstandingAccept) && !unattributedClaim) ||
    gateFailure?.kind === "saved" ||
    gateFailure?.kind === "recover" ||
    gateFailure?.kind === "changed";
  const gateActionsShown = gateHasSubject && gateIdleAndUnclaimed;
  // The chip jumps to the gate, so it waits for the gate's footer rather than pointing at a card
  // with nothing to click.
  const pendingChipVisible = Boolean(
    proposedWorkflow &&
    pendingProposalTurnId &&
    gateActionsShown &&
    gateOwnerIndex !== lastTurnIndex,
  );
  // Where a confirmed Accept leaves its receipt when the gate is not a narrative row's own card:
  // the narrative-less row it renders on, or after the transcript.
  gateReceiptAnchorRef.current = !gateOwnerRendersInline
    ? DETACHED_GATE_RECEIPT
    : gateOwnerNarrative
      ? null
      : (gateOwnerMessage?.id ?? null);
  const detachedReceiptShown =
    !gateHasSubject && acceptReceiptAnchor === DETACHED_GATE_RECEIPT;
  // A staged attachment counts as content: with only a file in the tray the button would
  // otherwise read as Stop during a turn, and clicking Send would cancel the turn instead.
  const hasComposerText =
    inputValue.trim().length > 0 ||
    attachments.length > 0 ||
    pendingAttachments.some((item) => item.status === "uploading");
  const showWorkingRow = isLoading;
  // A pending question outranks a live turn, as it does in the session pill.
  const composerStatus: EmberComposerStatus | null = hasPendingQuestion
    ? "waiting"
    : showWorkingRow
      ? "working"
      : null;
  // A live_browser-reason queued prompt parks with no active turn to stop, so
  // an empty composer's morph button would render as a guaranteed no-op "Send".
  // With text typed it does act — it adds to the parked prompt.
  const waitingOnQueueOnly =
    queuedPrompt?.reason === "live_browser" && !hasComposerText;
  // A Home handoff already shows its queued prompt as a bubble with its own footer, so the strip
  // would repeat it.
  const showQueuedStrip = Boolean(
    queuedPrompt && !messages.some((message) => message.id === queuedPrompt.id),
  );
  // A turn parked on a question cannot read the message until the user answers, and a sign-in in progress
  // keeps its card open until Done.
  const canSendNow = Boolean(
    queuedPrompt &&
    canSendQueuedPromptNow(queuedPrompt) &&
    turnObservablyRunning &&
    !isStopping &&
    !hasPendingQuestion &&
    !openPauseFrames.some((frame) => frame.signing_in) &&
    !isDemonstrating &&
    (inFlightRef.current ? turnChatIdRef.current : followedTurn?.chatId),
  );
  // A question pause ends isLoading, so the deletion shows its own disabled Stop rather than Send.
  const stopBlockedByDeletion = deletingCredentials && !hasComposerText;
  const showsStopGlyph =
    isStopping ||
    stopBlockedByDeletion ||
    (turnObservablyRunning && !hasComposerText);
  // Sent, no frame yet: the control reports the wait rather than an action, and
  // cancelSend's own guard is what makes a press in this window issue no cancel.
  const turnPendingFirstFrame =
    isLoading &&
    !turnObservablyRunning &&
    narrative.terminal === null &&
    followedTurn === null;
  const morphButtonPending = turnPendingFirstFrame && !hasComposerText;
  const morphButtonStarting =
    morphButtonPending && !isStopping && !waitingOnQueueOnly;
  // Attachments alone can't answer a question, so the last step needs a choice or text, and a
  // choice that asks for text needs it before any step moves on.
  const questionAnswerMissing =
    Boolean(composerQuestion) &&
    (questionStepper.advanceBlocked ||
      (questionStepper.isLast && questionStepper.answeredCount === 0)) &&
    (!turnObservablyRunning || hasComposerText);
  const morphButtonLabel = stopBlockedByDeletion
    ? DELETION_STOP_BLOCKED_REASON
    : isStopping
      ? "Stopping…"
      : waitingOnQueueOnly
        ? inDesktopApp()
          ? "Send disabled — Ember is starting"
          : "Send disabled — waiting for live browser"
        : morphButtonStarting
          ? "Starting…"
          : questionAnswerMissing
            ? "Send disabled — answer or skip the question"
            : composerQuestion && (!turnObservablyRunning || hasComposerText)
              ? questionStepper.isLast
                ? "Send answer"
                : "Next question"
              : queuedPrompt && hasComposerText
                ? queuedPrompt.origin === "typed"
                  ? "Add to the queued message"
                  : "Replace queued message"
                : !turnObservablyRunning
                  ? isLoading
                    ? "Queue for next turn"
                    : "Send"
                  : hasComposerText
                    ? "Queue for next turn"
                    : "Stop";
  const demonstrationNoteReady =
    demonstrationRecorder.phase === "recording" && inputValue.trim().length > 0;
  const addDemonstrationNote = async () => {
    const text = inputValue.trim();
    // The pause timer, a browser click and Enter can all fire before React re-renders the cleared composer.
    if (!demonstrationNoteReady || takenNoteTextRef.current === inputValue)
      return;
    takenNoteTextRef.current = inputValue;
    // Dictation keeps running across notes; this only takes what was heard so far.
    if (isSpeechListening) clearSpeechTranscript();
    lastDictatedTextRef.current = "";
    setInputValue("");
    if (!(await demonstrationRecorder.addNote(text))) {
      takenNoteTextRef.current = null;
      // Dictation rewrites the composer on every result, so it stops here to keep the failed note for a retry.
      if (isSpeechListening) cancelSpeech();
      setInputValue((current) =>
        [text, current.trim()].filter(Boolean).join(" "),
      );
    }
  };
  addDemonstrationNoteRef.current = addDemonstrationNote;
  const labelledFinishButton =
    isDemonstrating && demonstrationRecorder.phase === "recording";
  const demonstrationSendButtonLabel = demonstrationNoteReady
    ? "Add note"
    : demonstrationRecorder.phase === "recording"
      ? "Finish and build"
      : "Build the workflow";
  // While recording, typing still in a focused field is only counted once Done flushes it.
  const demonstrationNothingRecorded =
    demonstrationRecorder.phase !== "recording" &&
    demonstrationRecorder.actionCount === 0;
  const demonstrationSendButtonDisabled =
    !demonstrationNoteReady &&
    (demonstrationRecorder.busy || demonstrationNothingRecorded);
  const demonstrationSendButtonReason = demonstrationNothingRecorded
    ? demonstratesComputer
      ? "Do something first"
      : "Do something in the browser first"
    : null;

  // Saves for this agent alone ask no approval, so they have no receipt to sit under.
  const renderAgentSkillCards = (turn: TurnNarrativeState) =>
    SkillSavedCard
      ? skillSaves(turn)
          .filter((save) => save.scope === "workflow")
          .map((save) => (
            <SkillSavedCard
              key={save.toolCallId}
              name={save.name}
              previousVersion={save.previousVersion}
              savedVersion={save.version}
              workflowPermanentId={save.workflowPermanentId}
            />
          ))
      : null;

  const renderSkillWriteReceipt = (
    interaction: QuestionInteraction,
    review: SkillWriteReview,
  ) => {
    const save =
      review.action === "save"
        ? skillSave(
            [narrative, ...messages.map((message) => message.narrative)],
            interaction.tool_call_id,
          )
        : null;
    return (
      <Fragment key={interaction.interaction_id}>
        <SkillWriteReceipt interaction={interaction} review={review} />
        {SkillSavedCard && save?.scope === "organization" ? (
          <SkillSavedCard
            name={save.name}
            previousVersion={save.previousVersion}
            savedVersion={save.version}
            workflowPermanentId={save.workflowPermanentId}
          />
        ) : null}
      </Fragment>
    );
  };

  // Straight to the answer path rather than through handleSend, whose authoring and YAML-commit
  // guards would turn an enabled Send into a silent no-op.
  const sendQuestionTray = (options?: { omitCurrent?: boolean }) =>
    trayQuestion &&
    handleQuestionAnswer(trayQuestion, questionStepper.buildResponse(options));
  const jumpToQuestion = () => {
    questionCardNode?.scrollIntoView({ block: "center", behavior: "smooth" });
    questionCardNode?.focus({ preventScroll: true });
  };
  const questionCardStep = (
    interaction: QuestionInteraction,
  ): InlineCredentialStep | null => {
    const held =
      questionCardCredential?.interactionId === interaction.interaction_id
        ? questionCardCredential
        : null;
    if (!held) return null;
    const shown = {
      first: held.first,
      open: held.open,
      focusRequest: held.focusRequest,
      onOpenChange: setQuestionCardCredentialOpen,
    };
    if (credentialInQuestionCard?.resume_token === held.frame.resume_token) {
      const frame = credentialInQuestionCard;
      return {
        ...shown,
        outcome: null,
        expired: false,
        render: (step) => pauseCredentialCard(frame, undefined, step),
      };
    }
    const outcome = pauseOutcome(held.frame);
    if (outcome)
      return { ...shown, outcome, expired: false, render: () => null };
    // Expired, or no longer open: the step stays and the ask shows its own timed-out state.
    const frame = held.frame;
    return {
      ...shown,
      outcome: null,
      expired: !(Date.parse(frame.expires_at ?? "") > Date.now()),
      render: (step) => pauseCredentialCard(frame, undefined, step),
    };
  };
  const composerCredentialStep =
    inlineQuestions && composerQuestion
      ? questionCardStep(composerQuestion)
      : null;
  questionCardCredentialRef.current = composerCredentialStep
    ? { open: composerCredentialStep.open, first: composerCredentialStep.first }
    : null;
  const renderQuestionReceipt = (
    interaction: QuestionInteraction,
    credentialOutcomes: ResolvedCredentialCopy[] = [],
  ) =>
    interaction.account_group_review ? (
      <AccountGroupReceiptCard
        key={interaction.interaction_id}
        interaction={interaction}
        review={interaction.account_group_review}
        turnLive={
          narrative.turnId === interaction.turn_id &&
          narrative.terminal === null
        }
      />
    ) : interaction.account_group_cancel ? (
      <AccountGroupCancelReceipt
        key={interaction.interaction_id}
        interaction={interaction}
        review={interaction.account_group_cancel}
      />
    ) : interaction.account_group_resume ? (
      <AccountGroupResumeReceipt
        key={interaction.interaction_id}
        interaction={interaction}
        review={interaction.account_group_resume}
      />
    ) : interaction.credential_delete_review ? (
      <CredentialDeleteReceipt
        key={interaction.interaction_id}
        interaction={interaction}
        review={interaction.credential_delete_review}
      />
    ) : interaction.skill_write_review ? (
      renderSkillWriteReceipt(interaction, interaction.skill_write_review)
    ) : interaction.workflow_copy_review ? (
      <WorkflowCopyReceipt
        key={interaction.interaction_id}
        interaction={interaction}
        review={interaction.workflow_copy_review}
      />
    ) : inlineQuestions &&
      interaction.interaction_id === composerQuestion?.interaction_id ? (
      <QuestionCard
        key={interaction.interaction_id}
        interaction={interaction}
        stepper={questionStepper}
        disabled={isSubmittingQuestion || acceptUnresolved}
        lockReason={acceptUnresolved ? acceptHoldReason : null}
        cardRef={setQuestionCardNode}
        onSubmit={() => void sendQuestionTray()}
        onSkip={() => void sendQuestionTray({ omitCurrent: true })}
        onAnswerInComposer={() => textareaRef.current?.focus()}
        credential={composerCredentialStep}
      />
    ) : (
      <QuestionReceipt
        key={interaction.interaction_id}
        interaction={interaction}
        inline={inlineQuestions}
        credentialOutcomes={credentialOutcomes}
      />
    );
  // Inline, the plain question still waiting closes its turn, after Ember's reply. Once settled,
  // its summary sits under the step that asked it, so later work reads below it.
  const trailsTurn = (interaction: QuestionInteraction) =>
    inlineQuestions &&
    isPlainQuestion(interaction) &&
    (interaction.status === "pending" ||
      interaction.interaction_id === composerQuestion?.interaction_id);
  // One settled question and one settled sign-in share a summary card, as they shared the question
  // card. The card's own sign-in goes with the question that held it; when that is not known, a
  // lone settled question takes a lone sign-in.
  const credentialSharing = (
    interactions: QuestionInteraction[],
    credentialOutcomes: TrailingCredentialOutcome[],
  ): [QuestionInteraction | null, TrailingCredentialOutcome[]] => {
    const plain = interactions.filter(
      (item) => inlineQuestions && isPlainQuestion(item),
    );
    const only = plain.length === 1 ? plain[0]! : null;
    const holder = plain.find(
      (item) => item.interaction_id === questionCardCredential?.interactionId,
    );
    return holder && credentialOutcomes.every((item) => item.held !== null)
      ? [holder, credentialOutcomes.filter((item) => item.held)]
      : only && only.status !== "pending" && credentialOutcomes.length === 1
        ? [only, credentialOutcomes]
        : [null, []];
  };
  const trailingQuestions = (
    interactions: QuestionInteraction[],
    credentialOutcomes: TrailingCredentialOutcome[] = [],
    pendingCredentials: ReactNode[] = [],
  ) => {
    const trailing = interactions.filter(trailsTurn);
    const [sharer, shared] = credentialSharing(
      interactions,
      credentialOutcomes,
    );
    return trailing.length > 0 ||
      credentialOutcomes.length > shared.length ||
      pendingCredentials.length > 0 ? (
      <div className={`flex flex-col gap-2 ${TURN_ROW_INSET}`}>
        {credentialOutcomes.map((item, index) =>
          shared.includes(item) ? null : (
            <CredentialReceipt
              key={`credential-${index}`}
              outcome={item.outcome}
            />
          ),
        )}
        {trailing.map((item) =>
          renderQuestionReceipt(
            item,
            item === sharer ? shared.map((entry) => entry.outcome) : [],
          ),
        )}
        {pendingCredentials}
      </div>
    ) : null;
  };
  // A question renders under the step that asked it, like a plan or credential card.
  const anchoredQuestion = (
    interaction: QuestionInteraction,
    credentialOutcomes: ResolvedCredentialCopy[] = [],
  ): AnchoredTurnItem => {
    const receipt = renderQuestionReceipt(interaction, credentialOutcomes);
    return {
      key: `question-${interaction.interaction_id}`,
      toolCallId: interaction.tool_call_id,
      at: interaction.created_at,
      // Anchored cards span the turn's full width; the inline summary keeps the inset of the
      // question card it replaces.
      node:
        inlineQuestions && isPlainQuestion(interaction) ? (
          <div className={TURN_ROW_INSET}>{receipt}</div>
        ) : (
          receipt
        ),
    };
  };
  const anchoredQuestions = (
    interactions: QuestionInteraction[],
    credentialOutcomes: TrailingCredentialOutcome[] = [],
  ) => {
    const [sharer, shared] = credentialSharing(
      interactions,
      credentialOutcomes,
    );
    return interactions
      .filter((item) => !trailsTurn(item))
      .map((item) =>
        anchoredQuestion(
          item,
          item === sharer ? shared.map((entry) => entry.outcome) : [],
        ),
      );
  };
  const liveTurnShown =
    narrative.turnId !== null && narrative.terminal === null;
  // A sent message renders where the model received it; a pending one sits at the turn's newest step.
  const anchoredSteer = (steer: EmberSteerMessage): AnchoredTurnItem => ({
    key: `steer-${steer.steer_id}`,
    toolCallId: null,
    at: steer.delivered_at,
    node: <SteerReceipt text={steer.text} sending={false} />,
  });
  const anchoredScreenshot = (shot: TurnScreenshot): AnchoredTurnItem => ({
    key: `screenshot-${shot.artifactId}`,
    toolCallId: shot.toolCallId,
    at: shot.capturedAt,
    inline: true,
    node: <ScreenshotThumbnail artifactId={shot.artifactId} />,
  });
  if (liveTurnShown) {
    liveAnchored.push(
      ...anchoredQuestions(
        questionInteractions.filter(
          (item) => item.turn_id === narrative.turnId,
        ),
        liveCredentialOutcomes,
      ),
      ...narrative.steerMessages.map(anchoredSteer),
      ...pendingSteers.map((steer) => ({
        key: `steer-${steer.steerId}`,
        toolCallId: null,
        at: steer.sentAt,
        node: <SteerReceipt text={steer.text} sending />,
      })),
      ...narrative.screenshots.map(anchoredScreenshot),
    );
  }
  const cancelPendingQuestion = async () => {
    if (stopBlockedByDeletionRef.current) return;
    try {
      const client = await getClient(credentialGetter, "sans-api-v1");
      await client.post(`${EMBER_API_PREFIX}/cancel`, {
        cancel_token: questionCancelToken,
        ember_chat_id: emberChatId,
        source: "stop_button",
      });
      if (emberChatId) await loadChatInPlace(emberChatId);
    } catch {
      toast({
        title: "Could not cancel the question",
        description: "Please try again.",
        variant: "destructive",
      });
    }
  };

  const recordTaskDisabled =
    !onRecordTask || !canRecordTask || demonstrationUnavailable;
  const recordTaskUnavailableReason =
    authoringUnavailableReason ??
    (demonstrationUnavailableReason ? (
      <span className="block max-w-sm">{demonstrationUnavailableReason}</span>
    ) : demonstratesComputer ? (
      "Demonstrate task isn't ready yet"
    ) : (
      "Demonstrate task is available when the browser is ready"
    ));
  const startRecordTask = () => {
    if (refuseMutationDuringYamlCommit()) return;
    onRecordTask?.();
  };
  const composerDemonstrateDisabledReason = recordTaskDisabled
    ? recordTaskUnavailableReason
    : isDemonstrating
      ? "A demonstration is already open"
      : hasPendingQuestion
        ? "Answer Ember's question first"
        : isLoading
          ? "Wait for Ember to finish"
          : null;
  const composerHint = labelledFinishButton
    ? "Add context…"
    : composerPlaceholder({
        queuedPrompt: queuedPrompt
          ? queuedPrompt.origin === "typed"
            ? "add"
            : "replace"
          : null,
        isLoading,
        isWaitingForLiveBrowser,
        isDemonstrating,
        latestTurnIsAsk,
        askPartChoices: !trayPart?.choices.length
          ? "none"
          : questionStepper.choices[trayPart.part_id] === undefined
            ? "unpicked"
            : "picked",
        detailPrompt: questionStepper.detailPrompt,
        skillsAvailable: skillPicker.available,
      });
  const content = (
    <div
      className={
        docked
          ? chromeless
            ? "relative flex h-full w-full flex-col overflow-hidden text-foreground"
            : "relative flex h-full w-full flex-col overflow-hidden rounded-lg border border-border bg-slate-elevation1 text-foreground"
          : "fixed z-50 flex flex-col rounded-lg border border-border bg-slate-elevation1 text-foreground shadow-2xl"
      }
      style={
        docked
          ? undefined
          : {
              left: `${position.x}px`,
              top: `${position.y}px`,
              width: `${size.width}px`,
              height: `${size.height}px`,
            }
      }
    >
      {/* Header. The studio (chromeless) hosts History/New chat in its
          Ember pane header via useEmberHeaderStore — no row here. */}
      {chromeless ? null : (
        <div
          className={
            "flex items-center border-b border-border px-4" +
            (docked
              ? " h-14 shrink-0 justify-between"
              : " cursor-move justify-between py-2")
          }
          onMouseDown={docked ? undefined : handleMouseDown}
        >
          {chromeless ? null : (
            <div className="flex items-center gap-2">
              <h3 className="text-sm font-semibold text-foreground">
                {docked ? "Ember" : "Ember (Beta)"}
              </h3>
              {docked ? (
                <span className="rounded bg-slate-elevation3 px-1.5 py-0.5 text-[10px] font-semibold uppercase tracking-wide text-muted-foreground">
                  Beta
                </span>
              ) : null}
            </div>
          )}
          <div className="flex items-center gap-2">
            {/* A locked control takes no pointer events, so a press on it lands on its tooltip
                wrapper; stop it here before it starts a header drag. */}
            <span
              className="flex items-center gap-2"
              onMouseDown={(e) => e.stopPropagation()}
            >
              <EmberHistory
                workflowPermanentId={workflowPermanentId}
                currentChatId={emberChatId}
                onSelect={handleSelectHistoryChat}
                disabled={headerControlsDisabled}
                lockedReason={acceptHoldReason ?? undefined}
              />
              <TooltipProvider>
                <ControlTooltip
                  reason={acceptHoldReason}
                  blocked={acceptHoldReason !== null}
                >
                  <button
                    type="button"
                    disabled={newChatDisabled}
                    onClick={handleNewChat}
                    className="rounded border border-border px-2 py-1 text-xs text-muted-foreground hover:bg-accent hover:text-accent-foreground disabled:pointer-events-none disabled:opacity-50"
                  >
                    New chat
                  </button>
                </ControlTooltip>
              </TooltipProvider>
            </span>
            <div className="h-2 w-2 rounded-full bg-emerald-500"></div>
            <span className="text-xs text-muted-foreground">Active</span>
            {/* Only the floating window closes itself; docked chrome is external. */}
            {docked ? null : (
              <button
                type="button"
                onClick={() => onClose?.()}
                onMouseDown={(e) => e.stopPropagation()}
                className="ml-2 rounded p-1 text-muted-foreground hover:bg-accent hover:text-accent-foreground"
                title="Close"
              >
                <Cross2Icon className="h-4 w-4" />
              </button>
            )}
          </div>
        </div>
      )}

      {/* Messages */}
      <div className="relative min-h-16 flex-1">
        {/* `relative` holds the absolute sr-only texts in here. Without it they
            stick out below, and scrollIntoView moves the whole chat. */}
        <div ref={scrollRef} className="relative h-full overflow-y-auto p-4">
          <div className="space-y-3">
            {emptyChat ? (
              <div className="flex flex-col gap-6 px-1 pt-2 text-sm text-muted-foreground">
                <div>
                  <p className="text-base font-semibold text-foreground">
                    What should this agent do?
                  </p>
                  <p className="mt-1.5 leading-relaxed">
                    Describe the goal and the site, and mention any login it
                    needs.
                  </p>
                  <p className="mt-2 text-xs text-muted-foreground/80">
                    Try “Find the top post on Hacker News today”
                  </p>
                </div>

                <StartFromCards
                  className="[container-name:ember-actions] [container-type:inline-size]"
                  gridClassName="[@container_ember-actions_(min-width:440px)]:grid-cols-2"
                  onChat={startChatting}
                  uploadSOP={{
                    onFile: (file) => stageSopFile(file, sopAttachmentDraft()),
                    disabled: attachDisabledReason !== null,
                    tooltip: attachDisabledReason ?? undefined,
                  }}
                  recordTask={{
                    onSelect: startRecordTask,
                    disabled: recordTaskDisabled,
                    tooltip: recordTaskDisabled
                      ? recordTaskUnavailableReason
                      : undefined,
                  }}
                />
              </div>
            ) : null}
            <ConvoAggregatePill
              messages={messages}
              hasPendingQuestion={questionInteractions.some(
                (item) => item.status === "pending",
              )}
              isInFlight={
                !hasPendingQuestion &&
                (isLoading ||
                  (narrative.turnId !== null && narrative.terminal === null))
              }
            />
            {messages.flatMap((message, index) => {
              const turnInteractions = questionInteractions.filter(
                (item) => item.turn_id === message.narrative?.turnId,
              );
              const turnQuestions = turnInteractions.map((item) =>
                renderQuestionReceipt(item),
              );
              let questionsPlaced = false;
              const rendered = (() => {
                const isLastMessage = index === lastTurnIndex;
                if (
                  message.kind === "run_lifecycle" ||
                  message.sender === "product"
                ) {
                  return (
                    <RunLifecycleLine
                      key={message.id}
                      content={message.content}
                    />
                  );
                }
                if (message.kind === "template_inputs") {
                  return <CopyInputsCard key={message.id} />;
                }
                // The demonstration instruction falls through so its live action list renders under it.
                if (
                  message.kind === "status_notice" &&
                  message.id !== demonstrationMessageIdRef.current
                ) {
                  return (
                    <div key={message.id} role="status" aria-live="polite">
                      <MessageItem message={message} />
                    </div>
                  );
                }
                // Per-message frozen narrative. When an AI message carries a
                // frozen narrative, render the narrative card stack in place
                // of the legacy text bubble so the per-block cards survive
                // subsequent turns. The Accept/Reject controls render only on
                // the latest message AND while the proposal is pending review.
                // Rated by turnId while live (the row id is unknown until a history load) and by
                // messageId after a reload. Both render sites below use this one control.
                const ratable = message.sender === "ai" && !message.kind;
                const feedbackTurnId = ratable
                  ? (message.narrative?.turnId ?? null)
                  : null;
                const feedbackControl =
                  ratable && (feedbackTurnId || message.messageId) ? (
                    <FeedbackThumbs
                      className={TURN_ROW_INSET}
                      rating={message.feedback?.rating ?? null}
                      reason={message.feedback?.reason ?? null}
                      subtle={index !== latestRatableIndex}
                      prompt={
                        message.narrative?.turnFacts?.runId &&
                        (!nextStepShownTurnId ||
                          feedbackTurnId !== nextStepShownTurnId)
                          ? "Did this do what you asked?"
                          : undefined
                      }
                      onRate={(rating, reason) =>
                        rateAssistantTurn(
                          message.id,
                          {
                            messageId: message.messageId,
                            turnId: feedbackTurnId,
                          },
                          rating,
                          reason,
                        )
                      }
                    />
                  ) : null;
                if (message.sender === "ai" && message.narrative) {
                  questionsPlaced = true;
                  const turnId = message.narrative.turnId;
                  const {
                    choices,
                    adjacentMessage,
                    selectedConnectionId,
                    hasUnconsumedAdjacentMessage,
                  } = connectedAccountChoiceStateFor(messages, index);
                  // An accepted turn keeps its receipt even when its draft lists no blocks.
                  const showReviewGate =
                    shouldShowDiffCard(message.narrative) ||
                    (turnId !== null &&
                      (turnId === pendingProposalTurnId ||
                        acceptedTurnIds.has(turnId)));
                  const credentialAsk = isLoadingHistory
                    ? null
                    : terminalCredentialAskFor(
                        message,
                        isLastMessage,
                        credentialResolutions,
                        pauseCardResolutions,
                        strandedTerminalContinuations,
                        lateSavedLogins,
                      );
                  // Inline, the turn's sign-ins trail it, settled or still asking, as its questions do.
                  const trailingCredentialOutcomes: TrailingCredentialOutcome[] =
                    [];
                  let trailingCredentialAsk: ReactNode = null;
                  if (inlineQuestions && !isLoadingHistory) {
                    // A saved turn keeps no resume token, so the card's sign-in is found by its
                    // anchor when no other settled sign-in of the turn shares it. Failing that, a
                    // sign-in the server answered (not a local timeout) is the turn's one saved.
                    const heldInTurn = turnInteractions.some(
                      (item) =>
                        item.interaction_id ===
                        questionCardCredential?.interactionId,
                    )
                      ? questionCardCredential
                      : null;
                    const turnPauses =
                      message.narrative.credentialPauses.length > 0
                        ? message.narrative.credentialPauses
                        : message.narrative.credentialPause
                          ? [message.narrative.credentialPause]
                          : [];
                    const settledPauses = turnPauses.filter((pause) =>
                      historicalCredentialOutcome(pause, pauseCardResolutions),
                    );
                    const heldAnchor =
                      heldInTurn?.frame.anchor_tool_call_id ?? null;
                    const heldResolution = heldInTurn
                      ? pauseCardResolutions[heldInTurn.frame.resume_token]
                      : undefined;
                    const heldServerSaved =
                      heldInTurn !== null &&
                      heldResolution !== undefined &&
                      heldResolution.outcome !== "timeout" &&
                      answersTurnAsk(
                        heldInTurn.frame.reason,
                        heldResolution.outcome,
                      );
                    const anchored = settledPauses.filter(
                      (pause) =>
                        heldAnchor !== null &&
                        pause.anchorToolCallId === heldAnchor,
                    );
                    const heldSaved =
                      anchored.length === 1
                        ? anchored[0]!
                        : heldServerSaved && settledPauses.length === 1
                          ? settledPauses[0]!
                          : null;
                    const heldPause = (pause: (typeof turnPauses)[number]) =>
                      heldSaved ? pause === heldSaved : null;
                    message.narrative.credentialPauses
                      .slice(0, -1)
                      .forEach((pause) => {
                        const resolvedOutcome = historicalCredentialOutcome(
                          pause,
                          pauseCardResolutions,
                        );
                        if (resolvedOutcome)
                          trailingCredentialOutcomes.push({
                            outcome: resolvedCredentialCopy(
                              EARLIER_PICK_CARD_FRAME,
                              resolvedOutcome,
                            ),
                            held: heldPause(pause),
                          });
                      });
                    if (credentialAsk?.resolvedOutcome) {
                      trailingCredentialOutcomes.push({
                        outcome: resolvedCredentialCopy(
                          credentialAsk.frame,
                          credentialAsk.resolvedOutcome,
                          Boolean(credentialAsk.localResolution?.continued),
                        ),
                        held:
                          turnPauses.length > 0
                            ? heldPause(turnPauses[turnPauses.length - 1]!)
                            : heldSaved
                              ? false
                              : null,
                      });
                    } else if (credentialAsk) {
                      trailingCredentialAsk = inlineCredentialCard(
                        `terminal:${credentialAsk.turnId}`,
                        (step) =>
                          terminalCredentialCard(
                            credentialAsk,
                            undefined,
                            step,
                          ),
                      );
                    }
                  }
                  const credentialCard = (() => {
                    if (inlineQuestions) return null;
                    const ask = credentialAsk;
                    if (!ask) return null;
                    return dockedTerminalAsk?.turnId === ask.turnId ? (
                      <CredentialAskMarker />
                    ) : (
                      terminalCredentialCard(ask)
                    );
                  })();
                  const autoBoundCard = (() => {
                    if (isLoadingHistory || turnId === null) return null;
                    const autoBound = autoBoundReceiptFor(message);
                    if (!autoBound || !autoBoundReceiptIndexes.has(index))
                      return null;
                    // The receipt renders on any message (scrollback-safe). Before a Change it shows
                    // the auto-bound credential with a Change picker; after one, the local resolution
                    // routes into CredentialCard's existing "Continuing with 'X'…" receipt.
                    const localResolution = credentialResolutions[turnId];
                    const canContinue =
                      isLastMessage ||
                      strandedTerminalContinuations.has(turnId);
                    return (
                      <CredentialCard
                        frame={{
                          type: "credential_required",
                          reason: "workflow_credential_inputs_unbound",
                        }}
                        mode="auto-bound"
                        autoBound={autoBound}
                        // Not while a turn is in flight: the shared continue path would still record
                        // an optimistic "connected" even though it suppresses the actual send.
                        canChange={canContinue && !isLoading}
                        reloadKey={credentialsReloadKey}
                        resolvedOutcome={localResolution}
                        continued={Boolean(localResolution?.continued)}
                        // Change re-enters the same terminal-continue path a terminal ask pick uses
                        // (send "Use the credential <id> — continue", or open the add modal). A silent
                        // bind never has a live pause, so never the typed credential-response path.
                        onConnect={(credentialId, name) =>
                          credentialId
                            ? continueAfterTerminalConnect(
                                turnId,
                                credentialId,
                                name ?? localResolution?.name,
                                canContinue,
                              )
                            : openCredentialModal(null, turnId, canContinue)
                        }
                        onSkip={() => {}}
                      />
                    );
                  })();
                  const credentialPause = message.narrative.credentialPause;
                  // A pause resolved mid-turn renders where it was raised. A terminal ask ended the
                  // turn, so it stays last and actionable.
                  const credentialCardMidTurn =
                    credentialPause !== null &&
                    credentialPause.outcome !== "declined";
                  const turnPlan = turnPlans[index];
                  const anchored: AnchoredTurnItem[] = [];
                  if (turnPlan) {
                    anchored.push({
                      key: `plan-${turnPlan.toolCallId}`,
                      toolCallId: turnPlan.toolCallId,
                      node: (
                        <WorkPlanCard
                          items={turnPlan.items}
                          previous={planBefore(index)}
                          current={
                            liveTurnPlan === null &&
                            index === lastTurnPlanIndex &&
                            !messages
                              .slice(index + 1)
                              .some((later) => later.sender === "user")
                          }
                        />
                      ),
                    });
                  }
                  if (!isLoadingHistory && !inlineQuestions) {
                    // credentialPause is the last card; credentialPauses adds the turn's earlier ones.
                    const receiptTurn = message.narrative;
                    receiptTurn.credentialPauses
                      .slice(0, -1)
                      .forEach((pause, receiptIndex) => {
                        const resolvedOutcome = historicalCredentialOutcome(
                          pause,
                          pauseCardResolutions,
                        );
                        if (!resolvedOutcome) return;
                        anchored.push({
                          key: `credential-${receiptIndex}`,
                          toolCallId: credentialAnchorToolCallId(
                            receiptTurn,
                            pause.anchorToolCallId,
                          ),
                          node: (
                            <CredentialCard
                              frame={EARLIER_PICK_CARD_FRAME}
                              mode="terminal"
                              reloadKey={credentialsReloadKey}
                              resolvedOutcome={resolvedOutcome}
                              onConnect={() => {}}
                              onSkip={() => {}}
                            />
                          ),
                        });
                      });
                  }
                  if (credentialCard && credentialCardMidTurn) {
                    anchored.push({
                      key: "credential",
                      toolCallId: credentialAnchorToolCallId(
                        message.narrative,
                        credentialPause.anchorToolCallId,
                      ),
                      node: credentialCard,
                    });
                  }
                  if (autoBoundCard) {
                    anchored.push({
                      key: "credential-auto-bound",
                      toolCallId: credentialAnchorToolCallId(message.narrative),
                      node: autoBoundCard,
                    });
                  }
                  anchored.push(
                    ...anchoredQuestions(
                      turnInteractions,
                      trailingCredentialOutcomes,
                    ),
                    ...message.narrative.steerMessages.map(anchoredSteer),
                    ...message.narrative.screenshots.map(anchoredScreenshot),
                  );
                  return (
                    <div
                      key={message.id}
                      className="group/turn flex flex-col gap-2"
                      role="status"
                      aria-live="polite"
                    >
                      <AgentStepCallsLoaderContext.Provider
                        value={loadAgentStepCalls}
                      >
                        <NarrativeView
                          turn={message.narrative}
                          onBlockSelect={onBlockSelect}
                          workingRowActive={showWorkingRow}
                          anchored={anchored}
                        />
                      </AgentStepCallsLoaderContext.Provider>
                      {renderAgentSkillCards(message.narrative)}
                      {message.narrative.outputFiles.length > 0 ? (
                        <div className="flex flex-wrap gap-2">
                          {message.narrative.outputFiles.map((file) => (
                            <ArtifactDownloadLink
                              key={file.artifact_id}
                              artifactId={file.artifact_id}
                              className="inline-flex max-w-[220px] items-center gap-1 rounded border px-2 py-1 text-xs hover:bg-muted"
                              title={`Download ${file.filename}`}
                            >
                              <DownloadIcon className="size-3 shrink-0" />
                              <span className="truncate">{file.filename}</span>
                            </ArtifactDownloadLink>
                          ))}
                        </div>
                      ) : null}
                      {trailingQuestions(
                        turnInteractions,
                        trailingCredentialOutcomes,
                        trailingCredentialAsk ? [trailingCredentialAsk] : [],
                      )}
                      {isLastMessage &&
                      hasPendingQuestion &&
                      (choices.length > 0 ||
                        message.narrative.connectionCards.length > 0) ? (
                        <p className="text-xs text-muted-foreground">
                          {inlineQuestions
                            ? "Answer or skip the pending question before choosing an account."
                            : "Answer or cancel the pending question before choosing an account."}
                        </p>
                      ) : null}
                      {turnId !== null &&
                      choices.length > 0 &&
                      dockedAccountChoice?.turnId === turnId ? (
                        <ConnectedAccountChoiceMarker />
                      ) : turnId !== null && choices.length > 0 ? (
                        <ConnectedAccountChoiceCard
                          choices={choices}
                          selectedConnectionId={selectedConnectionId}
                          disabled={
                            !isLastMessage ||
                            hasUnconsumedAdjacentMessage ||
                            selectedConnectionId !== null ||
                            accountChoiceBusy(turnId)
                          }
                          onSelect={(connectionId) =>
                            handleConnectedAccountChoice(turnId, connectionId)
                          }
                        />
                      ) : null}
                      {message.narrative.canonicalWorkflowUnavailable ? (
                        <div className="rounded-lg border border-amber-500/40 bg-amber-500/10 p-3 text-sm">
                          <div className="font-medium">
                            This agent is no longer available
                          </div>
                          <div className="mt-1 text-xs text-muted-foreground">
                            Ember can&apos;t save or test changes to it. Open
                            another agent or create a new one to continue.
                          </div>
                          <Button
                            asChild
                            size="sm"
                            variant="secondary"
                            className="mt-3"
                          >
                            <Link to="/agents">Open Agents</Link>
                          </Button>
                        </div>
                      ) : null}
                      {message.narrative.connectionCards.map((card) => (
                        <ConnectionCard
                          key={connectionCardKey(card)}
                          card={card}
                          turnId={turnId}
                          postedAt={message.timestamp}
                          selectedConnectionId={
                            adjacentMessage?.sender === "user"
                              ? adjacentMessage.content
                              : null
                          }
                          onSelectionShown={rememberCardAccount}
                          disabled={
                            !isLastMessage ||
                            isLoading ||
                            hasPendingQuestion ||
                            turnId === null ||
                            acceptUnresolved ||
                            connectedAccountChoicePendingTurnId === turnId
                          }
                          onSelect={(connectionId) => {
                            if (turnId !== null)
                              handleConnectedAccountChoice(
                                turnId,
                                connectionId,
                              );
                          }}
                        />
                      ))}
                      {message.narrative.createdTriggers.map((trigger) => (
                        <LiveTriggerCreatedCard
                          key={trigger.eventTriggerId}
                          trigger={trigger}
                          onOpen={
                            hasTriggersPanel
                              ? () => openTriggerInPanel(trigger.eventTriggerId)
                              : undefined
                          }
                        />
                      ))}
                      {message.narrative.demonstrationOffer ? (
                        <DemonstrationOfferCard
                          disabled={
                            !isLastMessage ||
                            isLoading ||
                            hasPendingQuestion ||
                            isDemonstrating ||
                            recordTaskDisabled
                          }
                          disabledReason={
                            recordTaskDisabled
                              ? recordTaskUnavailableReason
                              : !isLastMessage
                                ? "Only the latest message can start a demonstration"
                                : "Demonstrate task is unavailable right now"
                          }
                          onStart={startRecordTask}
                        />
                      ) : null}
                      {showReviewGate ? (
                        <div className="space-y-2">
                          {index === gateIndex && pendingProposalRun ? (
                            <TestRunOutputCard
                              facts={pendingProposalRun}
                              workflow={proposedWorkflow}
                            />
                          ) : null}
                          <ReviewGateCard
                            docEditorEnabled={docEditorEnabled}
                            usesGmail={stagedProposalUsesGmail}
                            codeWarnings={proposalCodeWarnings}
                            turn={message.narrative}
                            pending={index === gateIndex && gateHasSubject}
                            verdict={
                              index === gateIndex && gateHasSubject
                                ? getPendingReviewGateVerdict(
                                    message.narrative,
                                    proposedWorkflow,
                                    pendingProposalMetadata,
                                  )
                                : getReviewGateVerdict(
                                    message.narrative,
                                    proposedWorkflow,
                                  )
                            }
                            settled={
                              turnId && acceptedTurnIds.has(turnId)
                                ? "accepted"
                                : turnId && rejectedTurnIds.has(turnId)
                                  ? "rejected"
                                  : null
                            }
                            actionsShown={gateActionsShown}
                            actionsEnabled={gateActionable}
                            hasProposal={Boolean(proposedWorkflow)}
                            acceptsEnabled={gateAcceptsEnabled}
                            onAccept={() => handleAcceptWorkflow()}
                            onAlwaysAccept={() => handleAcceptWorkflow(true)}
                            onReject={handleRejectWorkflow}
                            onReview={() =>
                              proposedWorkflow &&
                              handleReviewWorkflow(proposedWorkflow)
                            }
                            onTestEndToEnd={handleTestEndToEnd}
                            accepting={isAccepting}
                            failure={gateFailureKind}
                            onRetry={
                              gateFailureRetryable
                                ? retryGateFailure
                                : undefined
                            }
                            gateId={
                              turnId ? `copilot-gate-${turnId}` : undefined
                            }
                            flash={
                              turnId !== null && turnId === gateFlashTurnId
                            }
                            latestTurnCause={
                              index === gateIndex ? latestTurnCause : null
                            }
                          />
                        </div>
                      ) : null}
                      {!isLoadingHistory &&
                      isLastMessage &&
                      shouldShowConfirmCard(message.narrative) ? (
                        <ConfirmCard
                          disabled={acceptUnresolved}
                          lockReason={acceptHoldReason}
                          onConfirm={() => handleSend("Confirmed.")}
                          onChangeInstead={() => {
                            textareaRef.current?.focus();
                            adjustTextareaHeight();
                          }}
                        />
                      ) : null}
                      {credentialCardMidTurn ? null : credentialCard}
                      {nextStepTurn &&
                      nextStepTurn.turnId === turnId &&
                      workflowPermanentId &&
                      emberChatId ? (
                        <LiveNextStepCard
                          key={turnId}
                          turn={nextStepTurn}
                          workflowPermanentId={workflowPermanentId}
                          chatId={emberChatId}
                          captureEvent={captureEmberEvent}
                          onShown={setNextStepShownTurnId}
                        />
                      ) : null}
                      {message.narrative.terminal ? feedbackControl : null}
                    </div>
                  );
                }
                const isGateOwnerOrLast = index === gateIndex && gateHasSubject;
                const acceptedReceiptHere =
                  !gateHasSubject && acceptReceiptAnchor === message.id;
                const selectionReceipt = connectedAccountSelectionReceipt(
                  messages,
                  index,
                  cardAccounts,
                );
                const messageDemonstrationItems =
                  message.demonstrationItems ??
                  (message.id === demonstrationMessageIdRef.current &&
                  isDemonstrating
                    ? demonstrationItems
                    : undefined);
                const skillName =
                  message.sender === "user"
                    ? (message.skillName ??
                      pickedSkillAnswering(messages, index))
                    : undefined;
                const renderedMessage = (
                  <MessageItem
                    key={message.id}
                    message={
                      selectionReceipt
                        ? { ...message, content: selectionReceipt }
                        : message
                    }
                    skillName={skillName}
                    queuedStatus={
                      queuedPrompt?.id === message.id
                        ? {
                            text:
                              queuedPrompt.reason === "working"
                                ? "Queued — sends when this turn finishes."
                                : inDesktopApp()
                                  ? "Prompt queued. Waiting for Ember to start..."
                                  : "Prompt queued. Waiting for live browser...",
                            onCancel: composerQuestion
                              ? undefined
                              : () => restoreQueuedPromptToComposer(),
                          }
                        : null
                    }
                    footer={
                      isGateOwnerOrLast ||
                      acceptedReceiptHere ||
                      feedbackControl ? (
                        <div className="w-full space-y-2">
                          {isGateOwnerOrLast && pendingProposalRun ? (
                            <TestRunOutputCard
                              facts={pendingProposalRun}
                              workflow={proposedWorkflow}
                            />
                          ) : null}
                          {isGateOwnerOrLast || acceptedReceiptHere ? (
                            <ReviewGateCard
                              docEditorEnabled={docEditorEnabled}
                              usesGmail={stagedProposalUsesGmail}
                              codeWarnings={proposalCodeWarnings}
                              pending={isGateOwnerOrLast}
                              verdict={
                                isGateOwnerOrLast
                                  ? getPendingReviewGateVerdict(
                                      gateOwnerNarrative,
                                      proposedWorkflow,
                                      pendingProposalMetadata,
                                    )
                                  : getReviewGateVerdict(
                                      gateOwnerNarrative,
                                      proposedWorkflow,
                                    )
                              }
                              settled={acceptedReceiptHere ? "accepted" : null}
                              actionsShown={gateActionsShown}
                              actionsEnabled={gateActionable}
                              hasProposal={Boolean(proposedWorkflow)}
                              acceptsEnabled={gateAcceptsEnabled}
                              onAccept={() => handleAcceptWorkflow()}
                              onAlwaysAccept={() => handleAcceptWorkflow(true)}
                              onReject={handleRejectWorkflow}
                              onReview={() =>
                                proposedWorkflow &&
                                handleReviewWorkflow(proposedWorkflow)
                              }
                              onTestEndToEnd={handleTestEndToEnd}
                              accepting={isAccepting}
                              failure={gateFailureKind}
                              onRetry={
                                gateFailureRetryable
                                  ? retryGateFailure
                                  : undefined
                              }
                              latestTurnCause={latestTurnCause}
                            />
                          ) : null}
                          {feedbackControl}
                        </div>
                      ) : null
                    }
                  />
                );
                return messageDemonstrationItems?.length ? (
                  <Fragment key={message.id}>
                    {renderedMessage}
                    <div className={TURN_ROW_INSET}>
                      <WorkPlanCard
                        items={messageDemonstrationItems}
                        label="Your demonstration"
                        current={
                          message.id === demonstrationMessageIdRef.current &&
                          isDemonstrating
                        }
                      />
                    </div>
                    {message.id === demonstrationMessageIdRef.current &&
                    activeAttention === "demonstration_file" ? (
                      <div className={TURN_ROW_INSET}>
                        <DemonstrationFileMarker />
                      </div>
                    ) : null}
                    {message.id === demonstrationMessageIdRef.current &&
                    activeAttention === "demonstration_credential" ? (
                      <div className={TURN_ROW_INSET}>
                        <CredentialAskMarker />
                      </div>
                    ) : null}
                  </Fragment>
                ) : (
                  renderedMessage
                );
              })();
              // A turn's own view places its questions under the step that asked; any other row
              // lists them after itself, since that row is what asked.
              return questionsPlaced
                ? [rendered]
                : [rendered, ...turnQuestions];
            })}
            {startupPending && startupFailed && !recoveryControls ? (
              <div
                role="status"
                className="space-y-2 rounded-md border p-3 text-sm"
              >
                <p>
                  Could not check saved Ember changes. Save and chat actions are
                  paused.
                </p>
                <Button
                  variant="outline"
                  size="sm"
                  onClick={() => setStartupRetry((value) => value + 1)}
                >
                  Retry
                </Button>
              </div>
            ) : null}
            {recoveryBanner}
            {(gateHasSubject && !gateOwnerRendersInline) ||
            detachedReceiptShown ? (
              <div className="space-y-2">
                {pendingProposalRun ? (
                  <TestRunOutputCard
                    facts={pendingProposalRun}
                    workflow={proposedWorkflow}
                  />
                ) : null}
                <ReviewGateCard
                  docEditorEnabled={docEditorEnabled}
                  usesGmail={stagedProposalUsesGmail}
                  codeWarnings={proposalCodeWarnings}
                  pending={!detachedReceiptShown}
                  verdict={
                    detachedReceiptShown
                      ? getReviewGateVerdict(undefined, proposedWorkflow)
                      : getPendingReviewGateVerdict(
                          undefined,
                          proposedWorkflow,
                          pendingProposalMetadata,
                        )
                  }
                  settled={detachedReceiptShown ? "accepted" : null}
                  actionsShown={gateActionsShown}
                  actionsEnabled={gateActionable}
                  hasProposal={Boolean(proposedWorkflow)}
                  acceptsEnabled={gateAcceptsEnabled}
                  onAccept={() => handleAcceptWorkflow()}
                  onAlwaysAccept={() => handleAcceptWorkflow(true)}
                  onReject={handleRejectWorkflow}
                  onReview={
                    proposedWorkflow
                      ? () => handleReviewWorkflow(proposedWorkflow)
                      : // Reached in the gates that outlive the proposal they were opened over.
                        // There is nothing staged to open, and without `hasProposal` the card
                        // renders no Review, so nothing in the UI calls this.
                        () => {}
                  }
                  onTestEndToEnd={handleTestEndToEnd}
                  accepting={isAccepting}
                  failure={gateFailureKind}
                  onRetry={gateFailureRetryable ? retryGateFailure : undefined}
                  latestTurnCause={latestTurnCause}
                />
              </div>
            ) : null}
            {/*
            Instant-ack placeholder: fills the send→first-frame gap. isLoading +
            turnId===null is the whole gate — mutually exclusive with the live
            bubble below (turnId!==null), so the first frame swaps them in one
            render. The send-time reset (see handleSend) keeps turnId null on
            every send, including queued-then-drained follow-ups.
          */}
            {isLoading && !isLoadingHistory && narrative.turnId === null ? (
              <InstantAckPlaceholder />
            ) : null}
            {/*
            Bottom in-flight narrative bubble. Suppressed once the terminal
            RESPONSE has frozen the narrative into the latest AI message —
            otherwise the same turn would render twice.
          */}
            {visibleRecoveredPauseFrames.map((frame) =>
              inlineQuestions ? (
                frame.resume_token === heldCredentialToken ? null : (
                  <div
                    key={frame.resume_token}
                    className={`flex flex-col gap-2 ${TURN_ROW_INSET}`}
                  >
                    {(() => {
                      const outcome = pauseOutcome(frame);
                      return outcome ? (
                        <CredentialReceipt outcome={outcome} />
                      ) : (
                        inlineCredentialCard(
                          `pause:${frame.resume_token}`,
                          (step) => pauseCredentialCard(frame, undefined, step),
                        )
                      );
                    })()}
                  </div>
                )
              ) : frame.resume_token === dockedPauseFrame?.resume_token ? (
                <CredentialAskMarker
                  key={frame.resume_token}
                  message={frame.message}
                />
              ) : (
                pauseCredentialCard(frame)
              ),
            )}
            {narrative.turnId !== null && narrative.terminal === null && (
              <div
                className="flex flex-col gap-2"
                role="status"
                aria-live="polite"
              >
                <AgentStepCallsLoaderContext.Provider
                  value={loadAgentStepCalls}
                >
                  <NarrativeView
                    turn={narrative}
                    onBlockSelect={onBlockSelect}
                    workingRowActive={showWorkingRow}
                    anchored={liveAnchored}
                  />
                </AgentStepCallsLoaderContext.Provider>
                {renderAgentSkillCards(narrative)}
                {trailingQuestions(
                  questionInteractions.filter(
                    (item) => item.turn_id === narrative.turnId,
                  ),
                  liveCredentialOutcomes,
                  livePendingCredentials,
                )}
                {followedStopNotice?.turnId === narrative.turnId ? (
                  <MessageItem
                    message={{
                      id: `${followedStopNotice.turnId}-stop-notice`,
                      sender: "ai",
                      content: followedStopNotice.content,
                      kind: "status_notice",
                    }}
                  />
                ) : null}
              </div>
            )}
            {questionInteractions
              .filter(
                (item) =>
                  !(liveTurnShown && item.turn_id === narrative.turnId) &&
                  !messages.some(
                    (message) => message.narrative?.turnId === item.turn_id,
                  ),
              )
              .map((item) => renderQuestionReceipt(item))}
            {/* Turns recorded before plans rode their own tool call carry only the chat's latest plan. */}
            {lastTurnPlanIndex === -1 && liveTurnPlan === null ? (
              <WorkPlanCard items={workPlan} />
            ) : null}
          </div>
        </div>
        {!isPinned && !questionCardNode ? (
          <button
            type="button"
            onClick={jumpToLatest}
            className="absolute bottom-4 left-1/2 flex -translate-x-1/2 items-center gap-1 rounded-full border border-border bg-slate-elevation3 px-3 py-1 text-xs text-foreground shadow-md hover:bg-slate-elevation4"
          >
            <ChevronDownIcon className="h-3 w-3" />
            Jump to latest
          </button>
        ) : null}
      </div>

      {/* Input */}
      <div className="min-h-0 overflow-y-auto border-t border-border p-3">
        {pendingChipVisible || (autoAccept && emberChatId) ? (
          // One status strip: what Ember is doing, separate from the mode control above it.
          <div className="mb-2 flex items-center gap-2 border-t border-border/60 pt-1.5 text-[10.5px] text-muted-foreground">
            {pendingChipVisible ? (
              <button
                type="button"
                onClick={() => {
                  if (!pendingProposalTurnId) return;
                  document
                    .getElementById(`copilot-gate-${pendingProposalTurnId}`)
                    ?.scrollIntoView({ behavior: "smooth", block: "center" });
                  if (gateFlashTimer.current !== null) {
                    clearTimeout(gateFlashTimer.current);
                  }
                  setGateFlashTurnId(pendingProposalTurnId);
                  gateFlashTimer.current = setTimeout(() => {
                    setGateFlashTurnId(null);
                    gateFlashTimer.current = null;
                  }, 1100);
                }}
                className="flex min-w-0 items-center gap-1.5 rounded-sm text-muted-foreground hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              >
                <span
                  className="h-1.5 w-1.5 shrink-0 rounded-full bg-sky-400"
                  aria-hidden="true"
                />
                <span className="truncate">1 proposal pending</span>
                <span className="shrink-0 text-foreground underline underline-offset-2">
                  Review
                </span>
              </button>
            ) : null}
            {autoAccept && emberChatId ? (
              <div className="ml-auto flex min-w-0 items-center">
                <AutoAcceptChip
                  key={emberChatId}
                  chatId={emberChatId}
                  organizationId={organizationId}
                  captureProductEvent={captureProductEvent}
                  pendingFromChat={turningOffThisChat}
                  waitForAccept={async (turnOffChatId) => {
                    if (
                      startupPending ||
                      (deferredStartupClaim.current !== null &&
                        deferredStartupClaim.current.workflowPermanentId ===
                          workflowPermanentId)
                    ) {
                      throw new Error(EMBER_CHANGE_PENDING_MESSAGE);
                    }
                    // An Accept clicked while Turn off waits joins the chain, so wait until it stops growing.
                    const deadline = Date.now() + ACCEPT_SETTLE_CEILING_MS;
                    let settled: Promise<void> | undefined;
                    do {
                      settled = acceptsInFlight.current.get(turnOffChatId);
                      if (
                        settled &&
                        !(await settledWithin(settled, deadline - Date.now()))
                      ) {
                        throw new Error("Accept is still running");
                      }
                    } while (
                      settled !== acceptsInFlight.current.get(turnOffChatId)
                    );
                    const pending = workflowPermanentId
                      ? useWorkflowYamlEditorStore.getState().pendingAccepts[
                          workflowPermanentId
                        ]
                      : undefined;
                    if (pending?.snapshot.chatId === turnOffChatId) {
                      throw new Error(EMBER_CHANGE_PENDING_MESSAGE);
                    }
                  }}
                  onPendingChange={(pendingChatId, pending) =>
                    setTurningOffCounts((current) => {
                      const next = new Map(current);
                      const count =
                        (next.get(pendingChatId) ?? 0) + (pending ? 1 : -1);
                      if (count > 0) {
                        next.set(pendingChatId, count);
                      } else {
                        next.delete(pendingChatId);
                      }
                      return next;
                    })
                  }
                  onTurnedOff={(turnedOffChatId) => {
                    // The request can land after a switch to a chat whose setting it did not change.
                    if (turnedOffChatId !== emberChatIdRef.current) {
                      return;
                    }
                    setAutoAcceptFromWrite(false);
                    textareaRef.current?.focus();
                  }}
                />
              </div>
            ) : null}
          </div>
        ) : null}
        {composerStatus ? (
          <EmberWorkingStatus
            status={composerStatus}
            queued={Boolean(queuedPrompt)}
          />
        ) : null}
        {inputStatusText && composerStatus !== "working" ? (
          <div
            className="mb-3 text-xs text-muted-foreground"
            aria-live="polite"
          >
            {inputStatusText}
            {browserFailure && (
              <BrowserStartFailureActions failure={browserFailure} />
            )}
          </div>
        ) : null}
        <PendingGoalChangesCard />
        <SelectedBlockChip />
        {hasPendingQuestion &&
        (attachments.length > 0 ||
          pendingAttachments.some((item) => item.status === "uploading")) ? (
          // An answer goes through the question flow, which carries no files, so a file staged
          // before the question arrived would otherwise look like part of the answer.
          <p className="mb-1 text-xs text-muted-foreground">
            Attached files will be sent with your next message, not with your
            answer.
          </p>
        ) : null}
        {attachments.length > 0 || pendingAttachments.length > 0 ? (
          <div className="mb-2 flex flex-wrap gap-1.5">
            {attachments.map((attached) => (
              <AttachmentChip
                key={attached.file_id}
                filename={attached.filename}
                available={attached.available}
                onRemove={() => {
                  setAttachments((prev) =>
                    prev.filter((item) => item.file_id !== attached.file_id),
                  );
                  if (
                    !postedFileIds.current.has(attached.file_id) &&
                    !inFlightFileIds.current.has(attached.file_id) &&
                    // A page-exit delete is already on the wire for this one; a second request would
                    // race it, and the 404 loser would put the chip back for a file that is gone.
                    !reclaimingFiles.current.has(attached.file_id)
                  ) {
                    void deleteUnsentAttachment(attached);
                  }
                }}
              />
            ))}
            {pendingAttachments.map((pending) => (
              <AttachmentChip
                key={pending.localId}
                filename={pending.filename}
                status={pending.status}
                error={pending.error}
                onRemove={
                  pending.status === "error"
                    ? () =>
                        setPendingAttachments((prev) =>
                          prev.filter(
                            (item) => item.localId !== pending.localId,
                          ),
                        )
                    : undefined
                }
              />
            ))}
          </div>
        ) : null}
        <span className="sr-only" aria-live="polite">
          {queuedPrompt && composerStatus !== "working" ? "Message queued" : ""}
        </span>
        {trayQuestion?.account_group_review ? (
          <AccountGroupReviewCard
            key={trayQuestion.interaction_id}
            review={trayQuestion.account_group_review}
            draftTurn={trayDraftTurn}
            disabled={isSubmittingQuestion || acceptUnresolved}
            lockReason={acceptUnresolved ? acceptHoldReason : null}
            collapsed={questionTrayCollapsed}
            onCollapsedChange={setQuestionTrayCollapsed}
            onApprove={(selectedIds) =>
              void handleQuestionAnswer(trayQuestion, {
                account_group_decision: trayQuestion.account_group_review
                  ?.row_group
                  ? {
                      approved: true,
                      credential_ids: [],
                      item_keys: selectedIds,
                    }
                  : { approved: true, credential_ids: selectedIds },
              })
            }
            onDecline={() =>
              void handleQuestionAnswer(trayQuestion, {
                account_group_decision: { approved: false, credential_ids: [] },
              })
            }
            upNext={attentionUpNext}
          />
        ) : trayQuestion?.credential_delete_review ? (
          <CredentialDeleteReviewCard
            key={trayQuestion.interaction_id}
            review={trayQuestion.credential_delete_review}
            disabled={isSubmittingQuestion || acceptUnresolved}
            deleting={isDeleting(trayQuestion)}
            lockReason={acceptUnresolved ? acceptHoldReason : null}
            collapsed={questionTrayCollapsed}
            onCollapsedChange={setQuestionTrayCollapsed}
            onConfirm={(credentialIds) => {
              void handleQuestionAnswer(
                trayQuestion,
                { credential_ids: credentialIds },
                `${EMBER_API_PREFIX}/credential-deletion`,
              );
              // handleQuestionAnswer runs synchronously up to its send, so this is set only when a confirm went out.
              if (submittingQuestion.current)
                setConfirmingDeletion(trayQuestion);
            }}
            onCancel={() =>
              void handleQuestionAnswer(trayQuestion, { skipped: true })
            }
            upNext={attentionUpNext}
          />
        ) : trayQuestion?.skill_write_review ? (
          <SkillWriteReviewCard
            key={trayQuestion.interaction_id}
            review={trayQuestion.skill_write_review}
            disabled={isSubmittingQuestion || acceptUnresolved}
            lockReason={acceptUnresolved ? acceptHoldReason : null}
            collapsed={questionTrayCollapsed}
            onCollapsedChange={setQuestionTrayCollapsed}
            onDecide={(approved) =>
              void handleQuestionAnswer(trayQuestion, {
                account_group_decision: { approved, credential_ids: [] },
              })
            }
            upNext={attentionUpNext}
          />
        ) : trayQuestion?.workflow_copy_review ? (
          <WorkflowCopyReviewCard
            key={trayQuestion.interaction_id}
            review={trayQuestion.workflow_copy_review}
            disabled={isSubmittingQuestion || acceptUnresolved}
            copying={
              copyingInteractionId === trayQuestion.interaction_id ||
              Boolean(trayQuestion.workflow_copy_review.claimed_at)
            }
            lockReason={acceptUnresolved ? acceptHoldReason : null}
            collapsed={questionTrayCollapsed}
            onCollapsedChange={setQuestionTrayCollapsed}
            onCopy={(createWorkflow) =>
              void makeWorkflowCopy(trayQuestion, createWorkflow)
            }
            onDecline={() =>
              void handleQuestionAnswer(trayQuestion, { skipped: true })
            }
            upNext={attentionUpNext}
          />
        ) : trayQuestion?.account_group_cancel ? (
          <AccountGroupCancelCard
            key={trayQuestion.interaction_id}
            review={trayQuestion.account_group_cancel}
            disabled={isSubmittingQuestion || acceptUnresolved}
            lockReason={acceptUnresolved ? acceptHoldReason : null}
            collapsed={questionTrayCollapsed}
            onCollapsedChange={setQuestionTrayCollapsed}
            onDecide={(approved) =>
              void handleQuestionAnswer(trayQuestion, {
                account_group_decision: { approved, credential_ids: [] },
              })
            }
            upNext={attentionUpNext}
          />
        ) : trayQuestion?.account_group_resume ? (
          <AccountGroupResumeCard
            key={trayQuestion.interaction_id}
            review={trayQuestion.account_group_resume}
            disabled={isSubmittingQuestion || acceptUnresolved}
            lockReason={acceptUnresolved ? acceptHoldReason : null}
            collapsed={questionTrayCollapsed}
            onCollapsedChange={setQuestionTrayCollapsed}
            onDecide={(approved) =>
              void handleQuestionAnswer(trayQuestion, {
                account_group_decision: { approved, credential_ids: [] },
              })
            }
            upNext={attentionUpNext}
          />
        ) : (trayQuestion || trayCredentialKey) && inlineQuestions ? (
          questionCardVisible ? null : (
            <div className="flex flex-wrap items-center gap-x-2 gap-y-1 rounded-t-lg border border-b-0 border-amber-500/50 bg-amber-500/[0.06] px-3 py-1.5 text-xs [container-name:jump-bar] [container-type:inline-size]">
              <span
                aria-hidden
                className="size-2 shrink-0 rounded-full bg-amber-500"
              />
              <span className="min-w-0 grow basis-32 break-words font-semibold text-amber-700 dark:text-yellow-400">
                <span className="[@container_jump-bar_(min-width:340px)]:hidden">
                  Waiting on your answer
                </span>
                <span className="hidden [@container_jump-bar_(min-width:340px)]:inline">
                  Ember is waiting on your answer
                </span>
              </span>
              <Button
                size="sm"
                variant="ghost"
                className="ml-auto h-6 shrink-0 px-2 text-xs"
                aria-controls={QUESTION_CARD_ID}
                onClick={jumpToQuestion}
              >
                Jump to question
              </Button>
            </div>
          )
        ) : trayQuestion ? (
          <QuestionTray
            interaction={trayQuestion}
            stepper={questionStepper}
            // The answer path is fenced in `handleQuestionAnswer` and returns false silently, so a
            // tray that stays clickable under an unresolved Accept reports a submit that never
            // happened. Same gate and same reason as Cancel.
            disabled={isSubmittingQuestion || acceptUnresolved}
            lockReason={acceptUnresolved ? acceptHoldReason : null}
            collapsed={questionTrayCollapsed}
            onCollapsedChange={setQuestionTrayCollapsed}
            onSend={() => void sendQuestionTray()}
            // Skip on the last step sends what was answered, or skips the question outright.
            onSkip={() => void sendQuestionTray({ omitCurrent: true })}
            onAnswerInComposer={() => textareaRef.current?.focus()}
            onCancel={
              questionCancelToken
                ? () => void cancelPendingQuestion()
                : undefined
            }
            // Cancelling reloads the turn, which can stage a newer proposal for a pending
            // Accept to overwrite. Same reason the answer path is fenced.
            cancelDisabled={
              isLoading ||
              acceptUnresolved ||
              isSubmittingQuestion ||
              deletingCredentials
            }
            cancelTitle={
              deletingCredentials
                ? DELETION_STOP_BLOCKED_REASON
                : (acceptHoldReason ?? undefined)
            }
            upNext={attentionUpNext}
          />
        ) : null}
        {trayCredentialKey && (dockedPauseFrame || dockedTerminalAsk) ? (
          // Keyed so moving between asks never carries one ask's picker state into the next.
          <Fragment key={trayCredentialKey}>
            {dockedPauseFrame
              ? pauseCredentialCard(
                  dockedPauseFrame,
                  attentionTray(trayCredentialKey),
                )
              : dockedTerminalAsk
                ? terminalCredentialCard(
                    dockedTerminalAsk,
                    attentionTray(trayCredentialKey),
                  )
                : null}
          </Fragment>
        ) : null}
        {dockedAccountChoice ? (
          <ConnectedAccountChoiceCard
            choices={dockedAccountChoice.choices}
            selectedConnectionId={null}
            disabled={accountChoiceBusy(dockedAccountChoice.turnId)}
            onSelect={(connectionId) =>
              handleConnectedAccountChoice(
                dockedAccountChoice.turnId,
                connectionId,
              )
            }
            tray={attentionTray(`account:${dockedAccountChoice.turnId}`)}
          />
        ) : null}
        {showQueuedStrip && queuedPrompt ? (
          <QueuedMessageStrip
            text={queuedPrompt.content}
            attachments={queuedPrompt.attachments ?? []}
            onEdit={
              queuedPrompt.origin === "product" || composerQuestion
                ? undefined
                : () => restoreQueuedPromptToComposer()
            }
            onRemove={() => restoreQueuedPromptToComposer({ keepText: false })}
            onSendNow={
              canSendNow ? () => void sendQueuedPromptNow() : undefined
            }
          />
        ) : null}
        {skillPicker.list}
        <div
          role="group"
          aria-label="Ember message composer"
          onDragEnter={handleComposerDragEnter}
          onDragOver={handleComposerDragOver}
          onDragLeave={handleComposerDragLeave}
          onDrop={handleComposerDrop}
          className={cn(
            "relative flex flex-col overflow-hidden rounded-lg border border-input bg-slate-elevation2 transition-colors focus-within:border-ring",
            (showQueuedStrip || hasVisibleAttentionTray) && "rounded-t-none",
            hasVisibleAttentionTray && "border-amber-500/50",
            demonstrationRecorder.phase === "recording" && "border-[#a16207]",
            composerLit &&
              "focus-within:border-sky-600 focus-within:ring-2 focus-within:ring-sky-400/40 motion-safe:focus-within:animate-switch-focus-pulse dark:focus-within:border-sky-400",
          )}
        >
          {isDemonstrating ? (
            <div
              role="status"
              className={cn(
                "flex min-h-9 flex-wrap items-center justify-between gap-x-3 gap-y-1 px-3 py-1.5 text-xs",
                demonstrationRecorder.phase === "recording" &&
                  "border-b border-[#a16207]/30 bg-[#a16207]/[0.14]",
              )}
            >
              <div className="flex min-w-0 items-center gap-2 font-medium">
                {demonstrationRecorder.phase === "recording" ? (
                  <span
                    aria-hidden
                    className="h-2 w-2 shrink-0 rounded-full bg-red-500"
                  />
                ) : (
                  <PauseIcon
                    aria-hidden
                    className="h-3 w-3 shrink-0 text-muted-foreground"
                  />
                )}
                <span>
                  {demonstrationRecorder.restarting
                    ? "Restarting the browser"
                    : demonstrationRecorder.phase === "recording"
                      ? demonstrationRecorder.recordsMac
                        ? "Recording Mac"
                        : "Demonstrating"
                      : demonstrationRecorder.browserRestarted
                        ? "Demonstration interrupted"
                        : "Demonstration paused"}
                  {` · ${demonstrationRecorder.actionCount} ${
                    demonstrationRecorder.actionCount === 1
                      ? "action"
                      : "actions"
                  }`}
                </span>
              </div>
              <div className="flex shrink-0 items-center gap-3">
                {demonstrationRecorder.phase === "recording" &&
                demonstrationRecorder.macAvailable ? (
                  <button
                    type="button"
                    disabled={demonstrationRecorder.busy}
                    onClick={() => {
                      const recordMac = !demonstrationRecorder.macWanted;
                      demonstrationRecorder.setRecordMac(recordMac);
                      if (!recordMac) panesRef.current.openPane("browser");
                    }}
                    className="font-medium text-muted-foreground transition hover:text-foreground disabled:pointer-events-none disabled:opacity-50"
                  >
                    {demonstrationRecorder.macWanted
                      ? "Stop Mac"
                      : "Record this Mac"}
                  </button>
                ) : null}
                <button
                  type="button"
                  disabled={demonstrationRecorder.busy}
                  onClick={async () => {
                    if (!(await demonstrationRecorder.cancel())) return;
                    const messageId = demonstrationMessageIdRef.current;
                    demonstrationMessageIdRef.current = null;
                    setMessages((prev) =>
                      prev.filter((message) => message.id !== messageId),
                    );
                  }}
                  className="font-medium text-muted-foreground transition hover:text-foreground disabled:pointer-events-none disabled:opacity-50"
                >
                  Discard
                </button>
                {demonstrationRecorder.phase === "stopped" &&
                demonstrationRecorder.demonstrationId &&
                liveBrowserSessionId &&
                !demonstrationRecorder.limitReached &&
                !demonstrationRecorder.browserRestarted ? (
                  <button
                    type="button"
                    disabled={demonstrationRecorder.busy}
                    onClick={() => {
                      const demonstrationId =
                        demonstrationRecorder.demonstrationId;
                      if (demonstrationId) {
                        demonstrationRecorder.resume(demonstrationId);
                      }
                    }}
                    className="font-medium text-muted-foreground transition hover:text-foreground disabled:pointer-events-none disabled:opacity-50"
                  >
                    Resume
                  </button>
                ) : null}
              </div>
            </div>
          ) : null}
          {activeAttention === "demonstration_restart" && restartQuestion ? (
            <QuestionTray
              interaction={restartQuestion}
              stepper={restartStepper}
              disabled={demonstrationRecorder.busy}
              lockReason={null}
              {...attentionTray(restartQuestion.interaction_id)}
              embedded
              hideOther
              onSend={() => {
                const agreed =
                  restartStepper.choices.browser === RESTART_CHOICE_ID;
                // The recording stops for the restart, and its end clears what was said and not sent yet.
                if (agreed && isSpeechListening) void addDemonstrationNote();
                void demonstrationRecorder.answerRestartQuestion(agreed);
              }}
              onSkip={() =>
                void demonstrationRecorder.answerRestartQuestion(false)
              }
              onAnswerInComposer={() => undefined}
            />
          ) : null}
          {dockedDemonstrationCredential && demonstrationSensitiveField ? (
            <CredentialCard
              key={`${demonstrationSensitiveField.field}:${demonstrationSensitiveField.selector}:${demonstrationSensitiveField.url}`}
              frame={dockedDemonstrationCredential}
              mode="inline-pause"
              offerCredentials={demonstrationRecorder.canFillCredentials}
              reloadKey={credentialsReloadKey}
              onConnect={(credentialId) => {
                if (credentialId) {
                  demonstrationRecorder.fillCredential(credentialId);
                  return;
                }
                pendingCredentialConnect.current = null;
                pendingDemonstrationCredentialConnect.current = true;
                setCredentialModalOpen(true);
              }}
              onSkip={demonstrationRecorder.dismissSensitiveField}
              tray={{
                ...attentionTray(
                  `demonstration-credential:${demonstrationSensitiveField.field}:${demonstrationSensitiveField.selector}`,
                ),
                embedded: true,
              }}
            />
          ) : null}
          {activeAttention === "demonstration_file" &&
          demonstrationFileRequest ? (
            <DemonstrationFileTray
              label={demonstrationFileRequest.label}
              busy={demonstrationRecorder.fileBusy}
              onChoose={(file) => void demonstrationRecorder.chooseFile(file)}
              tray={{
                ...attentionTray(
                  `demonstration-file:${demonstrationFileRequest.label}`,
                ),
                embedded: true,
              }}
            />
          ) : null}
          {demonstrationRecorder.phase === "stopped" &&
          demonstrationRecorder.browserRestarted ? (
            <div className="border-b border-border px-3 py-1.5">
              <RunLifecycleLine
                content={
                  demonstrationRecorder.actionCount > 0
                    ? "The browser restarted, so the demonstration was interrupted. Build the workflow from the captured actions, or discard them to start over."
                    : "The browser restarted, so the demonstration was interrupted. Discard it to start over."
                }
              />
            </div>
          ) : null}
          {demonstrationRecorder.hasSkippedSensitiveField ? (
            <div className="border-b border-border px-3 py-1.5">
              <RunLifecycleLine content="Sensitive field skipped — its value was not recorded." />
            </div>
          ) : null}
          {isFileDragging ? (
            <div
              role="status"
              aria-live="polite"
              className="pointer-events-none absolute inset-0 z-10 flex items-center justify-center gap-2 rounded-lg border-2 border-dashed border-ring bg-slate-elevation2/95 text-sm font-medium text-foreground"
            >
              <FileIcon className="h-4 w-4" />
              Drop files to attach
            </div>
          ) : null}
          {/* While recording, the labelled send button drops to its own row when the text box would fall below 6.5rem. */}
          <div
            className={cn(
              "flex items-end gap-1.5 py-1.5 pl-3 pr-2",
              labelledFinishButton && "flex-wrap",
            )}
          >
            <div
              className={cn(
                "relative grid flex-1 grid-cols-1 overflow-hidden",
                labelledFinishButton ? "min-w-[6.5rem]" : "min-w-0",
              )}
            >
              {shownComposerSkill ? (
                <button
                  ref={composerSkillTokenRef}
                  type="button"
                  // Backspace at the start removes it from the keyboard; the click is for pointer and touch.
                  tabIndex={-1}
                  onMouseDown={(event) => event.preventDefault()}
                  onClick={() => {
                    setPickedSkill(null);
                    textareaRef.current?.focus();
                  }}
                  aria-label={`Remove skill ${shownComposerSkill}`}
                  className="absolute left-0 top-2 flex h-6 max-w-[min(240px,60%)] items-center text-[13px] hover:line-through"
                >
                  <SkillToken
                    id={COMPOSER_SKILL_ID}
                    name={shownComposerSkill}
                    title={`Remove skill ${shownComposerSkill}`}
                    className="max-w-full"
                  />
                </button>
              ) : null}
              {/* A textarea does not grow with its placeholder, so this copy gives the cell the height that the hint needs.
                  adjustTextareaHeight hides it once there is text, after it has read the chat's place. */}
              <span
                ref={composerHintCopyRef}
                aria-hidden
                className="invisible whitespace-pre-wrap break-words py-2 text-sm leading-6 [grid-area:1/1] max-md:text-base"
                style={{ textIndent: composerSkillIndent || undefined }}
              >
                {composerHint}
              </span>
              <textarea
                ref={setTextareaRef}
                data-testid="ember-composer"
                placeholder={composerHint}
                value={inputValue}
                onChange={(e) => setInputValue(e.target.value)}
                onFocus={() => setQuestionTrayCollapsed(false)}
                onBlur={() => setComposerLit(false)}
                onKeyDown={handleKeyPress}
                {...skillPicker.inputProps}
                aria-label={composerQuestion ? "Your response" : undefined}
                aria-describedby={
                  [
                    composerQuestion &&
                    !questionTrayCollapsed &&
                    !composerCredentialStep?.open
                      ? questionStepper.detailPrompt
                        ? `${QUESTION_PROMPT_ID} ${QUESTION_DETAIL_ID}`
                        : QUESTION_PROMPT_ID
                      : null,
                    shownComposerSkill ? COMPOSER_SKILL_ID : null,
                  ]
                    .filter(Boolean)
                    .join(" ") || undefined
                }
                onScroll={(event) => {
                  // The token is drawn over the textarea, so it scrolls with the first line.
                  const token = composerSkillTokenRef.current;
                  if (token)
                    token.style.transform = `translateY(${-event.currentTarget.scrollTop}px)`;
                }}
                disabled={
                  isDemonstrating && demonstrationRecorder.phase !== "recording"
                }
                rows={1}
                className="block min-h-10 w-full resize-none border-0 bg-transparent py-2 text-sm leading-6 text-foreground [grid-area:1/1] placeholder:text-muted-foreground focus:outline-none disabled:cursor-not-allowed disabled:opacity-50 max-md:text-base"
                style={{
                  minHeight: "40px",
                  maxHeight: inputValue ? "150px" : undefined,
                  overflowY: "hidden",
                  textIndent: composerSkillIndent || undefined,
                }}
              />
            </div>
            <input
              ref={attachmentInputRef}
              type="file"
              accept={ATTACHMENT_ACCEPT}
              className="hidden"
              onChange={(event) => {
                const file = event.target.files?.[0];
                // Reset first: picking the same file twice in a row fires no change event otherwise.
                event.target.value = "";
                if (file) void uploadAttachment(file);
              }}
            />
            {/* As tall as one textarea line box, so the controls center on the last line as the textarea grows. */}
            <div className="flex h-10 shrink-0 items-center gap-1.5">
              <DropdownMenu>
                <DropdownMenuTrigger asChild>
                  <button
                    type="button"
                    disabled={
                      attachDisabledReason !== null &&
                      composerDemonstrateDisabledReason !== null
                    }
                    title={
                      attachDisabledReason !== null &&
                      composerDemonstrateDisabledReason !== null
                        ? attachDisabledReason
                        : "Attach a file or demonstrate"
                    }
                    aria-label="Attach a file or demonstrate"
                    className="flex h-8 w-8 shrink-0 items-center justify-center rounded-full text-muted-foreground transition hover:bg-accent hover:text-accent-foreground disabled:opacity-50"
                  >
                    <PlusIcon className="h-4 w-4" />
                  </button>
                </DropdownMenuTrigger>
                <DropdownMenuContent side="top" align="start" className="w-64">
                  <DropdownMenuItem
                    disabled={attachDisabledReason !== null}
                    onSelect={() => attachmentInputRef.current?.click()}
                    className="items-start gap-2 p-2"
                  >
                    <FileIcon className="mt-0.5 h-4 w-4 shrink-0" />
                    <span className="min-w-0">
                      <span className="block">Attach a file</span>
                      <span className="block text-xs text-muted-foreground">
                        {attachDisabledReason ??
                          "A document, spreadsheet, or SOP for Ember"}
                      </span>
                    </span>
                  </DropdownMenuItem>
                  <DropdownMenuItem
                    disabled={composerDemonstrateDisabledReason !== null}
                    onSelect={startRecordTask}
                    className="items-start gap-2 p-2"
                  >
                    <span className="mt-0.5 flex h-4 w-4 shrink-0 items-center justify-center">
                      <span className="h-2.5 w-2.5 rounded-full bg-red-500" />
                    </span>
                    <span className="min-w-0">
                      <span className="block">Demonstrate task</span>
                      <span className="block text-xs text-muted-foreground">
                        {composerDemonstrateDisabledReason ??
                          demonstrateTaskHint(demonstratesComputer)}
                      </span>
                    </span>
                  </DropdownMenuItem>
                </DropdownMenuContent>
              </DropdownMenu>
              <SpeechInputButton
                isSupported={isSpeechSupported}
                isListening={isSpeechListening}
                isHearingSpeech={isSpeechHearing}
                disabled={
                  isDemonstrating && demonstrationRecorder.phase !== "recording"
                }
                onToggle={toggleSpeech}
                label={isDemonstrating ? "Dictate context" : undefined}
                className="h-8 w-8 rounded-full border-0 bg-transparent"
                iconClassName="h-3.5 w-3.5"
              />
            </div>
            <div
              className={cn(
                "flex h-10 shrink-0 items-center",
                labelledFinishButton && "ml-auto",
              )}
            >
              <TooltipProvider>
                <ControlTooltip
                  content={
                    isDemonstrating ? (
                      demonstrationSendButtonLabel
                    ) : acceptHoldReason ? (
                      <span className="block max-w-xs">{acceptHoldReason}</span>
                    ) : (
                      morphButtonLabel
                    )
                  }
                  reason={
                    isDemonstrating ? demonstrationSendButtonReason : undefined
                  }
                  blocked={
                    isDemonstrating
                      ? demonstrationSendButtonDisabled
                      : stopBlockedByDeletion ||
                        waitingOnQueueOnly ||
                        acceptUnresolved ||
                        questionAnswerMissing
                  }
                >
                  <button
                    type="button"
                    disabled={
                      isDemonstrating
                        ? demonstrationSendButtonDisabled
                        : stopBlockedByDeletion ||
                          waitingOnQueueOnly ||
                          isStopping ||
                          acceptUnresolved ||
                          questionAnswerMissing
                    }
                    aria-busy={
                      isDemonstrating ? demonstrationRecorder.busy : isStopping
                    }
                    onClick={() => {
                      if (isDemonstrating) {
                        void (demonstrationNoteReady
                          ? addDemonstrationNote()
                          : demonstrationRecorder.done());
                        return;
                      }
                      if (turnObservablyRunning && !hasComposerText) {
                        void cancelSend("stop_button");
                        return;
                      }
                      void handleSend();
                    }}
                    aria-label={
                      isDemonstrating
                        ? demonstrationSendButtonLabel
                        : morphButtonLabel
                    }
                    className={cn(
                      "relative flex h-9 shrink-0 items-center justify-center overflow-hidden rounded-lg bg-cta text-cta-foreground transition hover:bg-cta-hover focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:pointer-events-none disabled:cursor-not-allowed disabled:opacity-50",
                      labelledFinishButton
                        ? "gap-1.5 whitespace-nowrap px-3 text-sm font-medium active:scale-[0.97]"
                        : "w-9 active:scale-[0.92]",
                    )}
                  >
                    {!isDemonstrating &&
                    (showsStopGlyph || morphButtonStarting) ? (
                      <span
                        aria-hidden
                        data-testid="ember-stop-ring"
                        className={cn(
                          "absolute h-[22px] w-[22px] animate-spin rounded-full border-2 border-[color-mix(in_srgb,currentColor_20%,transparent)] border-t-current motion-reduce:animate-none",
                          isStopping && "paused",
                        )}
                      />
                    ) : null}
                    {isDemonstrating ? (
                      demonstrationRecorder.phase === "recording" &&
                      !demonstrationNoteReady ? (
                        <span
                          aria-hidden
                          className="h-2 w-2 rounded-[1.5px] bg-current"
                        />
                      ) : (
                        <ArrowUpIcon className="h-4 w-4" />
                      )
                    ) : showsStopGlyph ? (
                      <span
                        aria-hidden
                        className="h-2 w-2 rounded-[1.5px] bg-current"
                      />
                    ) : (
                      <ArrowUpIcon className="h-4 w-4" />
                    )}
                    {labelledFinishButton ? (
                      <span aria-hidden>{demonstrationSendButtonLabel}</span>
                    ) : null}
                  </button>
                </ControlTooltip>
              </TooltipProvider>
            </div>
          </div>
        </div>
      </div>

      {/* Resize Handles */}
      {!docked && (
        <>
          {/* Corners */}
          <div
            className="absolute bottom-0 right-0 z-10 h-3 w-3 cursor-nwse-resize"
            onMouseDown={(e) => handleResizeMouseDown(e, "se")}
            title="Resize"
          />
          <div
            className="absolute bottom-0 left-0 z-10 h-3 w-3 cursor-nesw-resize"
            onMouseDown={(e) => handleResizeMouseDown(e, "sw")}
            title="Resize"
          />
          <div
            className="absolute right-0 top-0 z-10 h-3 w-3 cursor-nesw-resize"
            onMouseDown={(e) => handleResizeMouseDown(e, "ne")}
            title="Resize"
          />
          <div
            className="absolute left-0 top-0 z-10 h-3 w-3 cursor-nwse-resize"
            onMouseDown={(e) => handleResizeMouseDown(e, "nw")}
            title="Resize"
          />
          {/* Edges */}
          <div
            className="absolute left-3 right-3 top-0 z-10 h-1 cursor-ns-resize"
            onMouseDown={(e) => handleResizeMouseDown(e, "n")}
            title="Resize"
          />
          <div
            className="absolute bottom-0 left-3 right-3 z-10 h-1 cursor-ns-resize"
            onMouseDown={(e) => handleResizeMouseDown(e, "s")}
            title="Resize"
          />
          <div
            className="absolute bottom-3 left-0 top-3 z-10 w-1 cursor-ew-resize"
            onMouseDown={(e) => handleResizeMouseDown(e, "w")}
            title="Resize"
          />
          <div
            className="absolute bottom-3 right-0 top-3 z-10 w-1 cursor-ew-resize"
            onMouseDown={(e) => handleResizeMouseDown(e, "e")}
            title="Resize"
          />
        </>
      )}
      {/* Mounted only while open: CredentialsModal pulls react-query at mount,
          so keeping it mounted-but-closed would tax every render for nothing. */}
      {credentialModalOpen ? (
        <CredentialsModal
          isOpen
          // A sign-in pause always needs a password credential; force the form
          // so a lingering ?type=credit-card/secret param can't open the wrong one.
          overrideType={CredentialModalTypes.PASSWORD}
          // Seed tested_url from the pause frame's login page so a quick-add
          // credential matches later asks. Terminal frames carry no URL — the
          // field stays empty then.
          defaultTestUrl={
            pendingDemonstrationCredentialConnect.current
              ? demonstrationSensitiveField?.url
              : pendingCredentialConnect.current?.frame?.login_page_urls?.[0]
          }
          editingCredential={
            pendingCredentialConnect.current?.editingCredential
          }
          defaultTotpType={
            pendingCredentialConnect.current?.frame?.reason ===
            "credential_missing_totp"
              ? "authenticator"
              : pendingCredentialConnect.current?.frame?.reason ===
                  "credential_email_setup"
                ? "email"
                : undefined
          }
          onOpenChange={(open) => {
            setCredentialModalOpen(open);
            if (!open) {
              // An address created in the editor is saved at once, so closing it can change this card too.
              if (
                pendingCredentialConnect.current?.frame?.reason ===
                "credential_email_setup"
              ) {
                setCredentialsReloadKey((key) => key + 1);
              }
              pendingCredentialConnect.current = null;
              pendingDemonstrationCredentialConnect.current = false;
            }
          }}
          allowFolderSelection
          onCredentialCreated={(credentialId, name) => {
            if (pendingDemonstrationCredentialConnect.current) {
              pendingDemonstrationCredentialConnect.current = false;
              setCredentialModalOpen(false);
              setCredentialsReloadKey((key) => key + 1);
              demonstrationRecorder.fillCredential(credentialId);
              return;
            }
            handleCredentialCreated(credentialId, name);
          }}
        />
      ) : null}
    </div>
  );

  // Outside the chat, which a docked chat may not render.
  const modeDialog = (
    <DemonstrationModeDialog
      open={demonstrationModeChoice !== null}
      browserOnThisMac={
        thisMacId !== null &&
        (!demonstrationModeChoice?.options.keepBrowser ||
          queryClient.getQueryData<DebugSessionApiResponse>([
            "debugSession",
            workflowPermanentId,
          ])?.desktop_machine_id === thisMacId)
      }
      browserFailed={demonstrationModeChoice?.failed ?? false}
      busy={movingDemonstrationBrowser || startOnBrowser !== null}
      onChoose={chooseDemonstrationMode}
      onCancel={cancelDemonstrationMode}
    />
  );
  if (docked) {
    return (
      <>
        {portalTarget ? createPortal(content, portalTarget) : null}
        {modeDialog}
      </>
    );
  }
  return (
    <>
      {content}
      {modeDialog}
    </>
  );
}
