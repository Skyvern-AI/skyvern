import { useActiveOrgId } from "@/store/ActiveOrgContext";
import { noAuthoringMachine, usePageSlots } from "@/store/PageSlots";
import {
  SaveRefusedError,
  SaveStaleError,
  useWorkflowHasChangesStore,
  useWorkflowSave,
} from "@/store/WorkflowHasChangesStore";
import {
  isEditorMutationLocked,
  selectEditorMutationLocked,
  useWorkflowYamlEditorStore,
} from "@/store/WorkflowYamlEditorStore";
import { useWorkflowTitleStore } from "@/store/WorkflowTitleStore";
import { runIsRetryWaiting } from "@/routes/workflows/workflowRun/runRetryState";
import { claimRunCompletionNotice } from "@/routes/workflows/workflowRun/runCompletionNotices";
import { useRunCompletionToast } from "@/routes/workflows/workflowRun/useRunCompletionToast";
import { AxiosError } from "axios";
import {
  ChevronDownIcon,
  ChevronUpIcon,
  PlayIcon,
  ReloadIcon,
  StopIcon,
} from "@radix-ui/react-icons";
import { useEffect, useRef, useState } from "react";
import { useBlockPlayRegistry } from "@/store/BlockPlayRegistryStore";
import { useLocation, useNavigate } from "react-router-dom";
import { useWorkflowPermanentId } from "@/routes/workflows/WorkflowPermanentIdContext";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useReactFlow } from "@xyflow/react";
import { usePostHog } from "posthog-js/react";

import { getClient } from "@/api/AxiosClient";
import {
  ProxyLocation,
  Status,
  type DebugLoginBlockCompatibilityResponse,
} from "@/api/types";
import { NoticeMe } from "@/components/NoticeMe";
import { StatusBadge } from "@/components/StatusBadge";
import { toast } from "@/components/ui/use-toast";
import { useLogging } from "@/hooks/useLogging";
import { useCredentialGetter } from "@/hooks/useCredentialGetter";
import { useFeatureFlag } from "@/hooks/useFeatureFlag";
import { WORKFLOW_INTEGRATION_UPDATES_ENABLED_FLAG } from "@/util/featureFlags";
import { useWorkflowStudioEnabled } from "@/hooks/useWorkflowStudioEnabled";
import { useOnChange } from "@/hooks/useOnChange";
import { useAutoplayStore } from "@/store/useAutoplayStore";

import { useNodeLabelChangeHandler } from "@/routes/workflows/hooks/useLabelChangeHandler";
import { useDuplicateNodeCallback } from "@/routes/workflows/hooks/useDuplicateNodeCallback";
import { useRequestDeleteNodeCallback } from "@/routes/workflows/hooks/useRequestDeleteNodeCallback";
import { useTransmuteNodeCallback } from "@/routes/workflows/hooks/useTransmuteNodeCallback";
import { useBrowserSessionRateLimit } from "@/routes/workflows/hooks/useBrowserSessionRateLimit";
import { useCredentialsQuery } from "@/routes/workflows/hooks/useCredentialsQuery";
import { useDebugSessionQuery } from "@/routes/workflows/hooks/useDebugSessionQuery";
import { useWorkflowQuery } from "@/routes/workflows/hooks/useWorkflowQuery";
import { useBlockRunTarget } from "@/routes/workflows/editor/hooks/useBlockRunTarget";
import { useWorkflowRunQuery } from "@/routes/workflows/hooks/useWorkflowRunQuery";
import { DebugSessionProfileIncompatibleDialog } from "@/routes/workflows/debugger/DebugSessionProfileIncompatibleDialog";
import {
  DEBUG_LOGIN_GATE_CREDENTIALS_PAGE_SIZE,
  decideDebugLoginPlayGate,
  gateActionFromBackendCompatibility,
  type CredentialsLoadState,
  type DebugSessionProfileIncompatibilityReason,
} from "@/routes/workflows/debugger/debugSessionProfileCompatibility";
import {
  debuggableWorkflowBlockTypes,
  type WorkflowBlockType,
  type WorkflowApiResponse,
  type WorkflowParameter,
  type Parameter,
} from "@/routes/workflows/types/workflowTypes";
import { getBlockParameterDependencies } from "@/routes/workflows/editor/debugger/getBlockParameterDependencies";
import { findWorkflowBlockByLabel } from "@/routes/workflows/workflowBlockUtils";
import { getInitialValues } from "@/routes/workflows/utils";
import { useDebuggerLastRunValuesStore } from "@/store/DebuggerLastRunValuesStore";
import { useBlockOutputStore } from "@/store/BlockOutputStore";
import { useDebugStore } from "@/store/useDebugStore";
import { useMissingStartUrlStore } from "@/store/MissingStartUrlStore";
import { useRequiredAttemptStore } from "../useRequiredAttemptStore";
import { useReviewAnnotation } from "../../review/reviewAnnotation";
import { ReviewBlockChanges, ReviewStatusChip } from "../../review/ReviewParts";
import { runAppendPanes, withPanesOpen } from "@/routes/workflows/studio/panes";
import { ControlTooltip } from "@/routes/workflows/studio/ControlTooltip";
import { useStudioPanes } from "@/routes/workflows/studio/useStudioPanes";
import { useWorkflowPanelStore } from "@/store/WorkflowPanelStore";
import { useRecordingLauncherStore } from "@/store/useRecordingLauncherStore";
import {
  demonstrationPrefixFromGraph,
  useDemonstrateFromBlockStore,
  type DemonstrateFromBlockTarget,
} from "@/store/useDemonstrateFromBlockStore";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Button } from "@/components/ui/button";

import {
  useWorkflowSettingsStore,
  type WorkflowSettingsState,
} from "@/store/WorkflowSettingsStore";
import { getJsonParseErrorDetail } from "@/util/jsonParseError";
import { cn, formatDate, toDate } from "@/util/utils";
import { statusIsRunningOrQueued } from "@/routes/tasks/types";

import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from "@/components/ui/tooltip";

import { EditableNodeTitle } from "../components/EditableNodeTitle";
import { NodeActionMenu } from "../NodeActionMenu";
import { WorkflowBlockIcon } from "../WorkflowBlockIcon";
import { workflowBlockTitle } from "../types";
import { MicroDropdown } from "./MicroDropdown";
import { BlockParametersDialog } from "./BlockParametersDialog";
import type { AppNode } from "..";
import {
  blockRunErrors,
  isMissingRequiredStartUrl,
} from "../../workflowEditorUtils";
import { getNodeBrowserUrlError } from "../../browserBlockUrl";
import { demonstrationInsertionFromNodes } from "../../workspaceAuthoringActions";
import { NodeGripHandle } from "./NodeGripHandle";
import {
  getDragGateReason,
  isDragGatedByMode,
} from "../../sortable/dragModeGate";
import { useIsCanvasLocked } from "../../controls/useIsCanvasLocked";
import { isBlockFinallyGated } from "../../sortable/finallyBlockGate";
import { collapsibleWorkflowBlockTypes } from "../../collapse/collapsibleBlockTypes";
import { isCollapseGated } from "../../collapse/collapseModeGate";
import {
  useIsBlockCollapsed,
  useNodeCollapseStore,
} from "../../collapse/useNodeCollapseStore";
import { useWorkflowEditorMode } from "../../hooks/useWorkflowEditorMode";
import { useWorkflowScopeReadOnly } from "../../WorkflowScopeContext";
import { ValidationFailureError } from "./ValidationFailureError";

function formatLabelList(labels: string[]): string {
  if (labels.length <= 1) return labels[0] ?? "";
  return `${labels.slice(0, -1).join(", ")} and ${labels[labels.length - 1]}`;
}

function isWorkflowParameter(param: Parameter): param is WorkflowParameter {
  return (
    param?.parameter_type === "workflow" &&
    "workflow_parameter_type" in param &&
    typeof param.workflow_parameter_type === "string" &&
    param.workflow_parameter_type.length > 0
  );
}

interface Transmutations {
  blockTitle: string;
  self: string;
  others: {
    label: string;
    reason: string;
    nodeName: string;
  }[];
}

interface Props {
  blockLabel: string; // today, this + wpid act as the identity of a block
  blockTitle?: string;
  disabled?: boolean;
  editable: boolean;
  extraActions?: React.ReactNode;
  // Mounted by the Doc for a step the canvas does not render: runs and registers
  // the play handle, and renders only the run dialogs.
  headless?: boolean;
  integrationLogo?: string;
  // Driven by useSortable in the parent HOC; defaults to false so this
  // file ships a static affordance with no behavioural change at call sites.
  isDragging?: boolean;
  nodeId: string;
  totpIdentifier: string | null;
  totpUrl: string | null;
  transmutations?: Transmutations;
  type: WorkflowBlockType;
}

type Payload = Record<string, unknown> & {
  block_labels: string[];
  block_outputs: Record<string, unknown>;
  browser_session_id: string | null;
  extra_http_headers: Record<string, string> | null;
  max_screenshot_scrolls: number | null;
  parameters: Record<string, unknown>;
  proxy_location: ProxyLocation;
  totp_identifier: string | null;
  totp_url: string | null;
  webhook_url: string | null;
  workflow_id: string;
  code_gen: boolean | null;
};

const getPayload = (opts: {
  blockLabels: string[];
  blockOutputs: Record<string, unknown>;
  browserSessionId: string | null;
  desktopMachineId: string | null;
  debugSessionId: string | null;
  codeGen: boolean | null;
  parameters: Record<string, unknown>;
  totpIdentifier: string | null;
  totpUrl: string | null;
  workflowPermanentId: string;
  workflowSettings: WorkflowSettingsState;
}): Payload | null => {
  const webhook_url = opts.workflowSettings.webhookCallbackUrl.trim();

  let extraHttpHeaders = null;

  try {
    extraHttpHeaders =
      opts.workflowSettings.extraHttpHeaders === null
        ? null
        : typeof opts.workflowSettings.extraHttpHeaders === "object"
          ? opts.workflowSettings.extraHttpHeaders
          : JSON.parse(opts.workflowSettings.extraHttpHeaders);
  } catch (e: unknown) {
    toast({
      variant: "warning",
      title: "Extra HTTP Headers",
      description: `Invalid extra HTTP Headers JSON: ${getJsonParseErrorDetail(
        String(opts.workflowSettings.extraHttpHeaders ?? ""),
        e,
      )}`,
    });
  }

  if (!opts.browserSessionId && !opts.desktopMachineId) {
    toast({
      variant: "warning",
      title: "Error",
      description: "No browser session ID found",
    });

    return null;
  }

  const payload: Payload = {
    block_labels: opts.blockLabels,
    block_outputs: opts.blockOutputs,
    // A run on a desktop machine uses that machine's own browser.
    browser_session_id: opts.desktopMachineId ? null : opts.browserSessionId,
    ...(opts.desktopMachineId
      ? { desktop_machine_id: opts.desktopMachineId }
      : {}),
    debug_session_id: opts.debugSessionId,
    code_gen: opts.codeGen,
    extra_http_headers: extraHttpHeaders,
    max_screenshot_scrolls: opts.workflowSettings.maxScreenshotScrollingTimes,
    parameters: opts.parameters,
    proxy_location: opts.workflowSettings.proxyLocation,
    totp_identifier: opts.totpIdentifier,
    totp_url: opts.totpUrl,
    webhook_url: webhook_url.length > 0 ? webhook_url : null,
    workflow_id: opts.workflowPermanentId,
  };

  return payload;
};

function NodeHeader({
  blockLabel,
  blockTitle: blockTitleOverride,
  disabled = false,
  editable,
  extraActions,
  headless = false,
  integrationLogo,
  isDragging = false,
  nodeId,
  totpIdentifier,
  totpUrl,
  transmutations,
  type,
}: Props) {
  const log = useLogging();
  const postHog = usePostHog();
  const mode = useWorkflowEditorMode();
  const workflowPermanentId = useWorkflowPermanentId();
  const { workflowRunId: activeWorkflowRunId, blockLabel: targetBlockLabel } =
    useBlockRunTarget();
  const blockOutputsStore = useBlockOutputStore();
  const debugStore = useDebugStore();
  const isCollapsed = useIsBlockCollapsed(blockLabel);
  const toggleBlockCollapsed = useNodeCollapseStore((s) => s.toggleBlock);
  const isCollapsible = collapsibleWorkflowBlockTypes.has(type);
  const { closeWorkflowPanel } = useWorkflowPanelStore();
  const workflowSettingsStore = useWorkflowSettingsStore();
  const reviewAnnotation = useReviewAnnotation();
  const blockReview =
    reviewAnnotation?.kind === "block" ? reviewAnnotation : null;
  const [label, setLabel] = useNodeLabelChangeHandler({
    id: nodeId,
    initialValue: blockLabel,
  });
  const blockTitle = blockTitleOverride ?? workflowBlockTitle[type];
  const duplicateNodeCallback = useDuplicateNodeCallback();
  const requestDeleteNodeCallback = useRequestDeleteNodeCallback();
  const transmuteNodeCallback = useTransmuteNodeCallback();
  const credentialGetter = useCredentialGetter();
  const navigate = useNavigate();
  const studioEnabled = useWorkflowStudioEnabled();
  const integrationUpdatesEnabled =
    useFeatureFlag(WORKFLOW_INTEGRATION_UPDATES_ENABLED_FLAG) === true;
  const queryClient = useQueryClient();
  const location = useLocation();
  const { resolveLivePanes, preserveNextEntry } = useStudioPanes();
  const { useAuthoringMachine = noAuthoringMachine } = usePageSlots();
  const authoringMachine = useAuthoringMachine(
    workflowPermanentId,
    type === "computer_use",
  );
  const browserDebuggable = debuggableWorkflowBlockTypes.has(type);
  // A computer_use block runs on a desktop machine, never in the debug browser.
  const runMachine = type === "computer_use" ? authoringMachine : null;
  const runMachineId = runMachine?.id ?? null;
  const {
    data: workflowRun,
    isError: statusUnavailable,
    isPlaceholderData,
  } = useWorkflowRunQuery({
    workflowRunId: activeWorkflowRunId,
  });
  // The hook withholds another run's payload, but not one retained across an org
  // switch — that changes the query key while the run id stays the same.
  const runStateIsLive = !statusUnavailable && !isPlaceholderData;
  const workflowRunIsRunningOrQueued =
    runStateIsLive &&
    workflowRun &&
    (statusIsRunningOrQueued(workflowRun) || runIsRetryWaiting(workflowRun));
  useRunCompletionToast(runStateIsLive && !headless ? workflowRun : undefined);
  const { isRateLimited } = useBrowserSessionRateLimit(workflowPermanentId);
  const { data: debugSession } = useDebugSessionQuery({
    workflowPermanentId,
    isRateLimited,
  });
  // A debug session hosted by a machine holds that machine, so a computer_use block runs inside the session.
  const sessionHoldsMachine =
    type === "computer_use" && Boolean(debugSession?.desktop_machine_id);
  const isDebuggable =
    browserDebuggable || runMachineId !== null || sessionHoldsMachine;
  const { data: workflow } = useWorkflowQuery({
    workflowPermanentId,
  });
  const saveWorkflow = useWorkflowSave();
  const reactFlow = useReactFlow<AppNode>();
  const activeOrgId = useActiveOrgId();

  const thisBlockIsPlaying =
    workflowRunIsRunningOrQueued &&
    targetBlockLabel !== undefined &&
    targetBlockLabel === blockLabel;

  const thisBlockIsTargetted =
    targetBlockLabel !== undefined && targetBlockLabel === blockLabel;

  const [workflowRunStatus, setWorkflowRunStatus] = useState(
    workflowRun?.status,
  );
  const {
    data: credentials,
    isLoading: credentialsIsLoading,
    isError: credentialsIsError,
    refetch: refetchCredentials,
  } = useCredentialsQuery({
    enabled: type === "login" && !!debugSession,
    page_size: DEBUG_LOGIN_GATE_CREDENTIALS_PAGE_SIZE,
  });
  const [profileIncompatibilityReason, setProfileIncompatibilityReason] =
    useState<DebugSessionProfileIncompatibilityReason | null>(null);
  const compatibilityLookupInFlightRef = useRef(false);
  const [showParamsDialog, setShowParamsDialog] = useState(false);
  const [parametersToPrompt, setParametersToPrompt] = useState<
    WorkflowParameter[]
  >([]);
  const [currentParamValues, setCurrentParamValues] = useState<
    Record<string, unknown>
  >({});
  const [paramsDemonstration, setParamsDemonstration] = useState<
    DemonstrateFromBlockTarget | undefined
  >();
  const [demonstrationTarget, setDemonstrationTarget] =
    useState<DemonstrateFromBlockTarget | null>(null);
  const startDemonstration = useRecordingLauncherStore(
    (state) => state.startDemonstration,
  );
  const demonstrationUnavailableReason = useRecordingLauncherStore(
    (state) => state.demonstrationUnavailableReason,
  );
  const { getAutoplay, setAutoplay } = useAutoplayStore();

  useEffect(() => {
    if (!debugSession || headless) {
      return;
    }

    const details = getAutoplay();

    if (
      workflowPermanentId === details.wpid &&
      blockLabel === details.blockLabel
    ) {
      setAutoplay(null, null);
      setTimeout(() => {
        runBlock.mutate({ codeGen: true });
      }, 100);
    }

    // on mount
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [debugSession]);

  useEffect(() => {
    setWorkflowRunStatus(workflowRun?.status);
  }, [workflowRun, setWorkflowRunStatus]);

  useOnChange(workflowRunStatus, (newValue, oldValue) => {
    if (!thisBlockIsTargetted) {
      return;
    }

    if (newValue !== oldValue && oldValue && newValue === Status.Completed) {
      queryClient.invalidateQueries({
        queryKey: ["block-outputs", workflowPermanentId],
      });
    }
  });

  const runBlock = useMutation({
    mutationKey: ["runBlock"],
    mutationFn: async (opts?: {
      codeGen: boolean;
      parameterOverrides?: Record<string, unknown>;
      prompted?: boolean;
      // Runs the blocks before this one to bring the browser to it for a demonstration.
      demonstration?: DemonstrateFromBlockTarget;
    }) => {
      if (integrationUpdatesEnabled)
        useRequiredAttemptStore.getState().attempt();
      closeWorkflowPanel();
      let demonstration = opts?.demonstration;
      let runLabels = [blockLabel];
      // The node the start-URL checks apply to: the first block that runs.
      let firstRunNodeId = nodeId;
      let firstRunLabel = blockLabel;
      if (demonstration) {
        // Read the graph the run is about to save, so edits since the dialog opened are what runs.
        const prefix = demonstrationPrefixFromGraph(
          reactFlow.getNodes(),
          reactFlow.getEdges(),
          nodeId,
        );
        if (!prefix || prefix.length === 0) {
          toast({
            variant: "destructive",
            title: "Can't run the blocks before this one",
            description:
              "Use Start from current page to demonstrate from where the browser is.",
          });
          throw new ValidationFailureError();
        }
        runLabels = prefix.map((block) => block.label);
        demonstration = { ...demonstration, prefixLabels: runLabels };
        firstRunNodeId = prefix[0]!.id;
        firstRunLabel = prefix[0]!.label;
      }

      // Compute errors against the full graph so per-block validators that
      // reference siblings/edges (loops, conditionals, validation block
      // ordering) behave correctly, then keep only the ones tagged with this
      // block's label so unrelated unfinished nodes don't block running this
      // one. Filter relies on the implicit contract that every validator
      // formats errors as `${label}: ${message}` - if that ever drifts,
      // errors for this block would silently slip past this gate.
      const blockErrors = runLabels.flatMap((runLabel) =>
        blockRunErrors(
          reactFlow.getNodes(),
          runLabel,
          activeOrgId,
          integrationUpdatesEnabled,
        ),
      );
      if (
        isMissingRequiredStartUrl(
          reactFlow.getNodes(),
          reactFlow.getEdges(),
          firstRunNodeId,
        )
      ) {
        useMissingStartUrlStore.getState().flag(firstRunNodeId);
        blockErrors.push(
          `${firstRunLabel}: URL is required. No earlier block opens a page, so the run would start on a blank page.`,
        );
      }
      const firstRunNode = reactFlow.getNode(firstRunNodeId) as
        | AppNode
        | undefined;
      const urlError = firstRunNode
        ? getNodeBrowserUrlError(firstRunNode)
        : null;
      if (urlError) {
        blockErrors.push(`${firstRunLabel}: ${urlError}`);
      }
      if (blockErrors.length > 0) {
        toast({
          variant: "destructive",
          title: "Can not run block because of errors:",
          description: (
            <div className="space-y-2">
              {blockErrors.map((error) => (
                <p key={error}>{error}</p>
              ))}
            </div>
          ),
        });
        // Throw a typed error so React Query routes to onError (not
        // onSuccess) without firing the generic "Failed to start" toast.
        throw new ValidationFailureError();
      }

      await saveWorkflow.mutateAsync(undefined);

      if (!workflowPermanentId) {
        log.error("Run block: there is no workflowPermanentId");
        toast({
          variant: "destructive",
          title: "Failed to start agent block run",
          description: "There is no workflowPermanentId",
        });
        return;
      }

      const machineId =
        demonstration || sessionHoldsMachine ? null : runMachineId;
      // A machine run uses the machine's own browser, so it does not wait on the hosted debug session.
      if (!debugSession && !machineId) {
        // TODO: kind of redundant; investigate if this is necessary; either
        // the logging sink should output to the console, or it should just
        // gather native console.error output.
        console.error("Run block: there is no debug session, yet");
        log.error("Run block: there is no debug session, yet");
        toast({
          variant: "destructive",
          title: "Failed to start agent block run",
          description: "There is no debug session, yet",
        });
        return;
      }

      const workflow = await queryClient.fetchQuery<WorkflowApiResponse>({
        queryKey: ["block", "workflow", workflowPermanentId],
        queryFn: async () => {
          const client = await getClient(credentialGetter);
          return client
            .get(`/workflows/${workflowPermanentId}`)
            .then((response) => response.data);
        },
      });

      const workflowParameters =
        workflow?.workflow_definition.parameters.filter(
          (parameter) => parameter.parameter_type === "workflow",
        );

      const lastRunValues = workflowPermanentId
        ? useDebuggerLastRunValuesStore
            .getState()
            .getLastRunValues(workflowPermanentId)
        : null;

      const parameters = getInitialValues(
        location,
        workflowParameters ?? [],
        lastRunValues,
      );

      // The pre-save check ran on the workflow as last loaded, so an input added since
      // (e.g. in the Doc) is only visible here: ask for it rather than run on an empty value.
      // Overrides can predate the save: only what the dialog just collected counts as answered.
      {
        const answered = opts?.prompted
          ? new Set(Object.keys(opts.parameterOverrides ?? {}))
          : new Set<string>();
        const merged = { ...parameters, ...opts?.parameterOverrides };
        const missing = [
          ...new Map(
            runLabels
              .flatMap((runLabel) =>
                getBlockParameterDependencies(
                  findWorkflowBlockByLabel(
                    workflow?.workflow_definition.blocks ?? [],
                    runLabel,
                  ) ?? undefined,
                  workflowParameters ?? [],
                ),
              )
              .map((parameter) => [parameter.key, parameter]),
          ).values(),
        ].filter((parameter) => {
          if (answered.has(parameter.key)) return false;
          const value = merged[parameter.key];
          if (value === undefined || value === null) return true;
          return (
            value === "" && parameter.workflow_parameter_type !== "boolean"
          );
        });
        if (missing.length > 0) {
          setCurrentParamValues(merged);
          setParametersToPrompt(missing);
          setParamsDemonstration(opts?.demonstration);
          setShowParamsDialog(true);
          throw new ValidationFailureError();
        }
      }

      // Merge with parameter overrides if provided
      const mergedParameters = opts?.parameterOverrides
        ? { ...parameters, ...opts.parameterOverrides }
        : parameters;

      const client = await getClient(credentialGetter, "sans-api-v1");

      const body = getPayload({
        blockLabels: runLabels,
        blockOutputs:
          blockOutputsStore.getOutputsWithOverrides(workflowPermanentId),
        browserSessionId: debugSession?.browser_session_id ?? null,
        desktopMachineId: machineId,
        debugSessionId: debugSession?.debug_session_id ?? null,
        codeGen: opts?.codeGen ?? false,
        parameters: mergedParameters,
        totpIdentifier,
        totpUrl,
        workflowPermanentId,
        workflowSettings: workflowSettingsStore,
      });

      if (!body) {
        log.error("Run block: could not construct run payload", {
          workflowPermanentId,
          blockLabel,
          debugSessionId: debugSession?.debug_session_id,
          browserSessionId: debugSession?.browser_session_id,
        });
        toast({
          variant: "destructive",
          title: "Failed to start agent block run",
          description: "Could not construct run payload",
        });
        return;
      }

      log.info("Run block: sending run payload", {
        workflowPermanentId,
        blockLabel,
        debugSessionId: debugSession?.debug_session_id,
        browserSessionId: debugSession?.browser_session_id,
      });

      const response = await client.post<Payload, { data: { run_id: string } }>(
        "/run/workflows/blocks",
        body,
      );
      return {
        response,
        mergedParameters,
        organizationId: workflow.organization_id,
        blockType: type,
        demonstration,
        browserSessionId: body.browser_session_id,
      };
    },
    onSuccess: (result) => {
      if (!result?.response) {
        log.error("Run block: no response", {
          workflowPermanentId,
          blockLabel,
          debugSessionId: debugSession?.debug_session_id,
          browserSessionId: debugSession?.browser_session_id,
        });
        toast({
          variant: "destructive",
          title: "Failed to start agent block run",
          description: "No response",
        });
        return;
      }

      const {
        response,
        mergedParameters,
        organizationId,
        blockType,
        demonstration,
        browserSessionId,
      } = result;
      const demonstrating = Boolean(demonstration);
      if (demonstration) {
        useDemonstrateFromBlockStore.getState().setPending({
          ...demonstration,
          runId: response.data.run_id,
          browserSessionId,
          retry: () => runBlock.mutate({ codeGen: false, demonstration }),
        });
      }

      postHog.capture("builder.block.run", {
        org_id: organizationId,
        workflow_permanent_id: workflowPermanentId,
        block_type: blockType,
      });

      if (workflowPermanentId) {
        useDebuggerLastRunValuesStore
          .getState()
          .setLastRunValues(workflowPermanentId, mergedParameters);
      }

      log.info("Run block: run started", {
        workflowPermanentId,
        blockLabel,
        debugSessionId: debugSession?.debug_session_id,
        browserSessionId: debugSession?.browser_session_id,
        runId: response.data.run_id,
      });

      if (!demonstrating) {
        toast({
          variant: "success",
          title: "Agent block run started",
          description: "The agent block run has been started successfully",
        });
      }

      if (studioEnabled) {
        // One navigation carries the pane state (open panes never move or
        // close; the run surfaces append); other query params intentionally
        // reset for the fresh run.
        const panes = withPanesOpen(resolveLivePanes(), runAppendPanes());
        // A run of several blocks has no single block to mark, so it names none.
        const search = new URLSearchParams(
          demonstrating
            ? { wr: response.data.run_id }
            : { wr: response.data.run_id, bl: label },
        );
        preserveNextEntry(`?${search.toString()}`, panes);
        // Under the short /runs/{wr} URL the run id is the pathname, so keep it
        // and only swap the search; from the editor it is a full studio path.
        if (location.pathname.startsWith("/runs/")) {
          navigate({ search: `?${search.toString()}` });
        } else {
          navigate(`/agents/${workflowPermanentId}/studio?${search}`);
        }
      } else {
        navigate(
          `/agents/${workflowPermanentId}/${response.data.run_id}/${label}/build`,
        );
      }
    },
    onError: (
      error:
        | AxiosError
        | ValidationFailureError
        | SaveRefusedError
        | SaveStaleError,
    ) => {
      // The block-validation gate threw a typed error and already showed
      // its own toast; don't stack the generic "Failed to start" on top.
      if (
        error instanceof ValidationFailureError ||
        error instanceof SaveRefusedError ||
        error instanceof SaveStaleError
      ) {
        return;
      }
      const detail = (error.response?.data as { detail?: string })?.detail;
      log.error("Run block: error", {
        workflowPermanentId,
        blockLabel,
        debugSessionId: debugSession?.debug_session_id,
        browserSessionId: debugSession?.browser_session_id,
        error,
        detail,
      });
      toast({
        variant: "destructive",
        title: "Failed to start agent block run",
        description: detail ?? error.message,
      });
    },
  });

  const cancelBlock = useMutation({
    mutationKey: ["cancelBlock"],
    mutationFn: async () => {
      if (!debugSession) {
        log.error("Cancel block: missing debug session", {
          workflowPermanentId,
          blockLabel,
        });
        toast({
          variant: "destructive",
          title: "Failed to cancel agent block run",
          description: "Missing debug session",
        });
        return;
      }

      const browserSessionId = debugSession.browser_session_id;
      const client = await getClient(credentialGetter);
      return client
        .post(
          `/runs/${browserSessionId}/workflow_run/${activeWorkflowRunId}/cancel/`,
        )
        .then((response) => response.data);
    },
    onSuccess: () => {
      log.info("Cancel block: canceled", {
        workflowPermanentId,
        blockLabel,
        debugSessionId: debugSession?.debug_session_id,
        browserSessionId: debugSession?.browser_session_id,
      });
      if (activeWorkflowRunId) {
        claimRunCompletionNotice(activeWorkflowRunId, () => {
          toast({
            variant: "success",
            title: "Agent Canceled",
            description: "The agent has been successfully canceled.",
          });
        });
      }
    },
    onError: (error: AxiosError) => {
      const detail = (error.response?.data as { detail?: string })?.detail;
      log.error("Cancel block: error", {
        workflowPermanentId,
        blockLabel,
        debugSessionId: debugSession?.debug_session_id,
        browserSessionId: debugSession?.browser_session_id,
        error,
        detail,
      });
      toast({
        variant: "destructive",
        title: "Error",
        description: detail ?? error.message,
      });
    },
  });

  const proceedWithPlay = () => {
    const blocks = workflow?.workflow_definition?.blocks ?? [];
    const numBlocksInWorkflow = blocks.length;

    // Get workflow parameters using type guard for proper type narrowing
    const workflowParameters = (
      workflow?.workflow_definition?.parameters ?? []
    ).filter(isWorkflowParameter);

    if (workflowParameters.length > 0) {
      const lastRunValues = workflowPermanentId
        ? useDebuggerLastRunValuesStore
            .getState()
            .getLastRunValues(workflowPermanentId)
        : null;
      const currentValues = getInitialValues(
        location,
        workflowParameters,
        lastRunValues,
      );
      const block = findWorkflowBlockByLabel(blocks, blockLabel);
      const parametersToRun = getBlockParameterDependencies(
        block ?? undefined,
        workflowParameters,
      );

      if (parametersToRun.length > 0) {
        setCurrentParamValues(currentValues);
        setParametersToPrompt(parametersToRun);
        setParamsDemonstration(undefined);
        setShowParamsDialog(true);
        return;
      }

      runBlock.mutate({
        codeGen: numBlocksInWorkflow === 1,
        parameterOverrides: currentValues,
      });
      return;
    }

    runBlock.mutate({ codeGen: numBlocksInWorkflow === 1 });
  };

  const handleOnPlay = async () => {
    // Fail-closed pre-flight: a still-loading credentials list (or an
    // errored / pagination-missed credential) can produce a null credential
    // profile that the compatibility check would misread as "compatible",
    // silently bypassing the mismatch modal. Block the play with a recovery
    // affordance until we have a definitive answer.
    const credentialsState: CredentialsLoadState = credentialsIsLoading
      ? "loading"
      : credentialsIsError
        ? "error"
        : "ready";
    const blocks = workflow?.workflow_definition?.blocks ?? [];
    const block = findWorkflowBlockByLabel(blocks, blockLabel);

    const gate = decideDebugLoginPlayGate({
      blockType: type,
      hasDebugSession: !!debugSession,
      credentialsState,
      block,
      credentials,
      pbsBrowserProfileId: debugSession?.pbs_browser_profile_id ?? null,
    });

    if (gate.kind === "block-loading") {
      toast({
        variant: "warning",
        title: "Loading credentials",
        description:
          "Credentials are still loading. Please try again in a moment.",
      });
      return;
    }

    if (gate.kind === "block-retry" && gate.reason === "credentials-error") {
      // Settled-in-error leaves the gate permanently blocked until React
      // Query refetches. Trigger a refetch and tell the user to try again;
      // the next click re-evaluates against the fresh query state.
      void refetchCredentials();
      toast({
        variant: "warning",
        title: "Couldn't load credentials",
        description: "Retrying — try Play again once the toast clears.",
      });
      return;
    }

    if (gate.kind === "block-retry" && gate.reason === "credential-not-found") {
      // The credential the LoginBlock references is not in the bounded
      // useCredentialsQuery window (paginated past it, deleted, etc.).
      // Refetching the same page can't fix that, so ask the backend to
      // resolve the credential through the org-scoped lookup the run path
      // uses, and apply that verdict directly.
      if (!workflowPermanentId) {
        toast({
          variant: "warning",
          title: "Couldn't verify credential",
          description:
            "Workflow context not ready. Refresh the page and try again.",
        });
        return;
      }
      if (compatibilityLookupInFlightRef.current) {
        toast({
          variant: "warning",
          title: "Checking compatibility…",
          description: "Already verifying the credential — please wait.",
        });
        return;
      }
      compatibilityLookupInFlightRef.current = true;
      try {
        const client = await getClient(credentialGetter, "sans-api-v1");
        const response = await client.get<
          unknown,
          { data: DebugLoginBlockCompatibilityResponse }
        >(`/debug-session/${workflowPermanentId}/login-block-compatibility`, {
          params: { block_label: blockLabel },
        });
        const verdict = gateActionFromBackendCompatibility(response.data);
        if (verdict.kind === "show-modal") {
          setProfileIncompatibilityReason(verdict.reason);
          return;
        }
        if (verdict.kind === "block-retry") {
          toast({
            variant: "warning",
            title: "Couldn't verify credential",
            description:
              "The credential lookup returned an unexpected response. Try Play again, or refresh the page.",
          });
          return;
        }
        proceedWithPlay();
        return;
      } catch (error) {
        log.error("Compatibility lookup failed", {
          workflowPermanentId,
          blockLabel,
          error,
        });
        toast({
          variant: "warning",
          title: "Couldn't verify credential",
          description:
            "The credential lookup didn't complete. Try Play again, or refresh the page.",
        });
        return;
      } finally {
        compatibilityLookupInFlightRef.current = false;
      }
    }

    if (gate.kind === "show-modal") {
      setProfileIncompatibilityReason(gate.reason);
      return;
    }

    proceedWithPlay();
  };

  const handleOnCancel = () => {
    cancelBlock.mutate();
  };

  const isRunning =
    runStateIsLive &&
    (workflowRun ? statusIsRunningOrQueued(workflowRun) : false);
  const createdAt = toDate(workflowRun?.created_at ?? "", null);
  const finishedAt = toDate(workflowRun?.finished_at ?? "", null);
  const dt = finishedAt
    ? formatDate(finishedAt)
    : createdAt
      ? formatDate(createdAt)
      : null;

  const isReadOnlyScope = useWorkflowScopeReadOnly();
  const isCanvasLocked = useIsCanvasLocked();
  const dragGatedByMode = isDragGatedByMode({ isCanvasLocked });
  const duplicateDisabledReason = isBlockFinallyGated(
    blockLabel,
    workflowSettingsStore.finallyBlockLabel,
  )
    ? "Finally block must run last"
    : null;

  // Read-only canvases (compare/diff) drop the grip entirely - the handle
  // is inert there, so a faded button is just visual noise.
  let gripHandle: React.ReactNode = null;
  if (!isReadOnlyScope) {
    const gripHandleElement = (
      <NodeGripHandle
        isDragging={isDragging}
        disabled={dragGatedByMode}
        blockLabel={blockLabel}
      />
    );
    const dragGateReason = dragGatedByMode
      ? getDragGateReason({ isCanvasLocked })
      : null;
    gripHandle = dragGatedByMode ? (
      <TooltipProvider delayDuration={200}>
        <Tooltip>
          <TooltipTrigger asChild>
            <span tabIndex={0} className="inline-flex">
              {gripHandleElement}
            </span>
          </TooltipTrigger>
          {dragGateReason && <TooltipContent>{dragGateReason}</TooltipContent>}
        </Tooltip>
      </TooltipProvider>
    ) : (
      gripHandleElement
    );
  }

  const mutationLocked = useWorkflowYamlEditorStore(selectEditorMutationLocked);
  const collapseToggleGated =
    mutationLocked ||
    isCollapseGated({
      isReadOnlyScope,
      isCanvasLocked,
    });
  const collapseLabel = isCollapsed ? "Expand block" : "Collapse block";
  const saveBlockedReason = useWorkflowHasChangesStore(
    (state) => state.saveBlockedReason,
  );
  const isContainedNode = Boolean(reactFlow.getNode(nodeId)?.parentId);
  const canDemonstrate = Boolean(
    workflowPermanentId &&
    !headless &&
    !isReadOnlyScope &&
    browserDebuggable &&
    !isContainedNode,
  );
  // Read at click time so the target follows the current graph, unsaved edits included.
  const buildDemonstrationTarget = (): DemonstrateFromBlockTarget | null => {
    if (!workflowPermanentId || !canDemonstrate) return null;
    const nodes = reactFlow.getNodes();
    const edges = reactFlow.getEdges();
    const bounds = demonstrationInsertionFromNodes(nodes, {
      previous: edges.find((edge) => edge.target === nodeId)?.source ?? null,
      next: edges.find((edge) => edge.source === nodeId)?.target ?? null,
    });
    if (!bounds) return null;
    const prefix = demonstrationPrefixFromGraph(nodes, edges, nodeId);
    const finallyBlockLabel = workflowSettingsStore.finallyBlockLabel;
    return {
      workflowPermanentId,
      blockLabel,
      prefixLabels: prefix?.map((block) => block.label) ?? [],
      insertion: { ...bounds, replace_label: blockLabel },
      // A block run also runs the agent's finally block, which would move the browser off this step.
      runUnavailableReason: finallyBlockLabel
        ? `This agent's finally block (${finallyBlockLabel}) runs after the blocks before this one and would move the browser off this step.`
        : prefix === null
          ? "A condition or branch comes before this block, so Skyvern can't run the earlier blocks on their own."
          : null,
    };
  };
  const demonstrationPending = useDemonstrateFromBlockStore(
    (state) => state.pending !== null,
  );
  // Running a block saves the workflow first.
  const playInert =
    workflowRunIsRunningOrQueued ||
    !workflowPermanentId ||
    (debugSession === undefined && runMachineId === null) ||
    Boolean(saveBlockedReason);

  const playHandlers = useRef({ play: handleOnPlay, stop: handleOnCancel });
  playHandlers.current = { play: handleOnPlay, stop: handleOnCancel };
  const playingNow = Boolean(thisBlockIsPlaying);
  const registerPlay = useBlockPlayRegistry((s) => s.register);
  const unregisterPlay = useBlockPlayRegistry((s) => s.unregister);
  useEffect(() => {
    if (!isDebuggable) return;
    registerPlay(nodeId, {
      play: () => void playHandlers.current.play(),
      stop: () => playHandlers.current.stop(),
      inert: playInert || runBlock.isPending,
      playing: playingNow,
      stopping: cancelBlock.isPending,
      source: headless ? "doc" : "canvas",
    });
    return () => unregisterPlay(nodeId, headless ? "doc" : "canvas");
  }, [
    headless,
    isDebuggable,
    nodeId,
    playInert,
    playingNow,
    cancelBlock.isPending,
    registerPlay,
    runBlock.isPending,
    unregisterPlay,
  ]);

  const collapseToggleButton =
    isCollapsible &&
    (mode === "build" ||
      type === "for_loop" ||
      type === "while_loop" ||
      type === "conditional") ? (
      <TooltipProvider delayDuration={300}>
        <Tooltip>
          <TooltipTrigger asChild>
            <button
              type="button"
              aria-label={collapseLabel}
              aria-expanded={!isCollapsed}
              disabled={collapseToggleGated}
              onClick={(e) => {
                e.stopPropagation();
                if (collapseToggleGated || isEditorMutationLocked()) return;
                toggleBlockCollapsed(
                  workflowPermanentId ?? "__global__",
                  blockLabel,
                );
              }}
              className={cn("nodrag nopan rounded p-1 hover:bg-muted", {
                "pointer-events-none opacity-50": collapseToggleGated,
              })}
            >
              {isCollapsed ? (
                <ChevronDownIcon className="size-5" />
              ) : (
                <ChevronUpIcon className="size-5" />
              )}
            </button>
          </TooltipTrigger>
          <TooltipContent>{collapseLabel}</TooltipContent>
        </Tooltip>
      </TooltipProvider>
    ) : null;

  const demonstrateDisabledReason =
    playInert || demonstrationPending || runBlock.isPending
      ? "Wait for the current run to finish"
      : !startDemonstration
        ? (demonstrationUnavailableReason ??
          "Ember can't start a demonstration right now")
        : null;
  const canRunDemonstrationPrefix = Boolean(
    demonstrationTarget &&
    demonstrationTarget.prefixLabels.length > 0 &&
    !demonstrationTarget.runUnavailableReason,
  );
  const prefixList = demonstrationTarget
    ? formatLabelList(demonstrationTarget.prefixLabels)
    : "";

  const runDialogs = (
    <>
      <BlockParametersDialog
        open={showParamsDialog}
        onOpenChange={setShowParamsDialog}
        blockLabel={blockLabel}
        inDoc={headless}
        parameters={parametersToPrompt}
        initialValues={currentParamValues}
        onSubmit={(values) => {
          const numBlocksInWorkflow = (
            workflow?.workflow_definition.blocks ?? []
          ).length;
          runBlock.mutate(
            {
              codeGen: paramsDemonstration ? false : numBlocksInWorkflow === 1,
              parameterOverrides: values,
              prompted: true,
              demonstration: paramsDemonstration,
            },
            {
              onSuccess: () => {
                // Close dialog on success - navigation and last-run-value
                // persistence happen in the mutation's onSuccess.
                setShowParamsDialog(false);
              },
              // On error, dialog stays open so user can retry. Toast is shown by mutation's onError.
            },
          );
        }}
        isLoading={runBlock.isPending}
      />
      <DebugSessionProfileIncompatibleDialog
        open={profileIncompatibilityReason !== null}
        reason={profileIncompatibilityReason}
        onContinue={() => {
          setProfileIncompatibilityReason(null);
          proceedWithPlay();
        }}
        onCancel={() => setProfileIncompatibilityReason(null)}
      />
      {demonstrationTarget && (
        <Dialog
          open
          onOpenChange={(open) => {
            if (!open) setDemonstrationTarget(null);
          }}
        >
          <DialogContent className="max-w-lg">
            <DialogHeader>
              <DialogTitle>Demonstrate {blockLabel}</DialogTitle>
              <DialogDescription>
                {canRunDemonstrationPrefix
                  ? `Skyvern runs ${prefixList} in the browser first. When ${
                      demonstrationTarget.prefixLabels.length === 1
                        ? "it finishes"
                        : "they finish"
                    }, the browser is yours: show how to do ${blockLabel}, then press Done. Ember rewrites this block from what you show.`
                  : `${
                      demonstrationTarget.runUnavailableReason
                        ? `${demonstrationTarget.runUnavailableReason} Get the browser to ${blockLabel} yourself, then`
                        : "In the browser,"
                    } show how to do ${blockLabel} and press Done. Ember rewrites this block from what you show.`}
              </DialogDescription>
            </DialogHeader>
            <DialogFooter>
              <Button
                variant="ghost"
                onClick={() => setDemonstrationTarget(null)}
              >
                Cancel
              </Button>
              <Button
                variant={canRunDemonstrationPrefix ? "secondary" : "default"}
                onClick={() => {
                  setDemonstrationTarget(null);
                  startDemonstration?.({
                    insertion: demonstrationTarget.insertion,
                    keepBrowser: true,
                  });
                }}
              >
                {demonstrationTarget.prefixLabels.length > 0
                  ? "Start from current page"
                  : "Start demonstrating"}
              </Button>
              {canRunDemonstrationPrefix && (
                <Button
                  onClick={() => {
                    setDemonstrationTarget(null);
                    runBlock.mutate({
                      codeGen: false,
                      demonstration: demonstrationTarget,
                    });
                  }}
                >
                  Run and demonstrate
                </Button>
              )}
            </DialogFooter>
          </DialogContent>
        </Dialog>
      )}
    </>
  );

  if (headless) return runDialogs;

  return (
    <>
      {thisBlockIsTargetted ? (
        <div className="flex w-full animate-[auto-height_1s_ease-in-out_forwards] items-center justify-between overflow-hidden pb-4 pt-1">
          {isRunning ? (
            <div>
              <ReloadIcon className="animate-spin" />
            </div>
          ) : null}
          {dt ? <div className="text-sm opacity-70">{dt}</div> : <span />}
          <div>
            {!statusUnavailable ? (
              <StatusBadge status={workflowRun?.status ?? "pending"} />
            ) : null}
          </div>
        </div>
      ) : null}

      <header className="group relative !mt-0 flex h-[2.75rem] justify-between gap-2">
        <div
          className={cn("flex min-w-0 gap-2", {
            "opacity-50": thisBlockIsPlaying,
          })}
        >
          {/* Overlays the node cards' px-6 gutter instead of reserving flex
          space for the hover-only grip. */}
          {!isReadOnlyScope && (
            <div className="absolute -left-6 top-0 flex w-6 justify-center">
              {isBlockFinallyGated(
                blockLabel,
                workflowSettingsStore.finallyBlockLabel,
              ) ? (
                <TooltipProvider delayDuration={300}>
                  <Tooltip>
                    <TooltipTrigger asChild>
                      <div>
                        <NodeGripHandle blockLabel={blockLabel} disabled />
                      </div>
                    </TooltipTrigger>
                    <TooltipContent>
                      Finally block runs last - reorder to a different position
                    </TooltipContent>
                  </Tooltip>
                </TooltipProvider>
              ) : (
                gripHandle
              )}
            </div>
          )}
          <div className="flex h-[2.75rem] w-[2.75rem] shrink-0 items-center justify-center rounded border border-border dark:border-slate-600">
            {/* Without shrink-0, a long label or subtitle in the sibling
            column steals width from this box before its own min-content. */}
            <WorkflowBlockIcon
              workflowBlockType={type}
              className="size-6"
              integrationLogo={integrationLogo}
            />
          </div>
          <div className="flex min-w-0 flex-col gap-1">
            <EditableNodeTitle
              value={blockLabel}
              editable={editable}
              onChange={(value) => {
                // The label handler queues edits while the graph is locked.
                useWorkflowTitleStore.getState().recordEmberGraphEdit();
                setLabel(value);
              }}
              titleClassName={cn("text-base", {
                "text-muted-foreground line-through":
                  blockReview?.status === "removed",
              })}
              // A negative margin here would shrink this auto-width column's
              // measured size and clip short values via max-w-full, so the
              // padding is offset with relative/left (paint-only) instead.
              inputClassName="relative -left-1 px-1 text-base"
            />

            <div className="flex items-center gap-2">
              {transmutations && transmutations.others.length ? (
                <div className="flex items-center gap-1">
                  <span className="text-xs text-muted-foreground">
                    {transmutations.blockTitle}
                  </span>
                  <NoticeMe trigger="viewport">
                    <MicroDropdown
                      selections={[
                        transmutations.self,
                        ...transmutations.others.map((t) => t.label),
                      ]}
                      selected={transmutations.self}
                      onChange={(label) => {
                        const transmutation = transmutations.others.find(
                          (t) => t.label === label,
                        );

                        if (!transmutation) {
                          return;
                        }

                        transmuteNodeCallback(nodeId, transmutation.nodeName);
                      }}
                    />
                  </NoticeMe>
                </div>
              ) : (
                <span
                  className="min-w-0 flex-1 truncate text-xs text-muted-foreground"
                  title={blockTitle}
                >
                  {blockTitle}
                </span>
              )}
              {workflowSettingsStore.finallyBlockLabel === blockLabel && (
                <span className="rounded bg-amber-600/20 px-1.5 py-0.5 text-[10px] font-medium text-amber-700 dark:text-amber-400">
                  Runs on any outcome
                </span>
              )}
            </div>
          </div>
        </div>
        <div className="pointer-events-auto ml-auto flex items-center gap-2">
          {blockReview?.showStatus && blockReview.status !== "unchanged" ? (
            <ReviewStatusChip status={blockReview.status} />
          ) : null}
          {extraActions}
          {thisBlockIsPlaying && (
            <div className="ml-auto">
              <TooltipProvider delayDuration={300}>
                <Tooltip>
                  <TooltipTrigger asChild>
                    <button
                      type="button"
                      aria-label="Stop this block"
                      disabled={cancelBlock.isPending}
                      onClick={() => {
                        handleOnCancel();
                      }}
                      className="nodrag nopan rounded p-1 hover:bg-red-500 hover:text-black disabled:opacity-50"
                    >
                      {cancelBlock.isPending ? (
                        <ReloadIcon className="size-6 animate-spin" />
                      ) : (
                        <StopIcon className="size-6" aria-hidden />
                      )}
                    </button>
                  </TooltipTrigger>
                  <TooltipContent>Stop this block</TooltipContent>
                </Tooltip>
              </TooltipProvider>
            </div>
          )}
          {(debugStore.isDebugMode || debugStore.blockRunsEnabled) &&
            isDebuggable && (
              <TooltipProvider delayDuration={300}>
                <ControlTooltip
                  content={
                    runMachine && !sessionHoldsMachine
                      ? `Run this block on ${runMachine.name}`
                      : "Run this block"
                  }
                  reason={
                    saveBlockedReason
                      ? `Save is paused: ${saveBlockedReason}`
                      : null
                  }
                  blocked={Boolean(saveBlockedReason)}
                  side="top"
                  wrapperClassName="nodrag nopan"
                >
                  <button
                    type="button"
                    aria-label="Run this block"
                    // Must match the click guard below: any inert state the
                    // attribute misses is a control that still takes focus
                    // and announces as enabled while doing nothing. isPending
                    // adds the in-flight case, where the spinner branch used
                    // to carry no handler and a second click would re-enter.
                    disabled={playInert || runBlock.isPending}
                    onClick={() => {
                      // Same inert set the icon used to express with
                      // pointer-events-none; the click now lands on the
                      // button (its padding was a dead zone before).
                      if (playInert) {
                        return;
                      }
                      void handleOnPlay();
                    }}
                    className={cn(
                      "nodrag nopan rounded p-1 disabled:pointer-events-none disabled:opacity-50",
                      {
                        "hover:bg-muted": workflowRunIsRunningOrQueued,
                      },
                    )}
                  >
                    {runBlock.isPending ? (
                      <ReloadIcon className="size-6 animate-spin" />
                    ) : (
                      <PlayIcon
                        aria-hidden
                        className={cn("size-6", {
                          "fill-gray-500 text-muted-foreground dark:text-gray-500":
                            playInert,
                        })}
                      />
                    )}
                  </button>
                </ControlTooltip>
              </TooltipProvider>
            )}
          {collapseToggleButton}
          {disabled ? null : (
            <div>
              <div
                className={cn("rounded p-1 hover:bg-muted", {
                  "pointer-events-none opacity-50":
                    workflowRunIsRunningOrQueued,
                })}
              >
                <NodeActionMenu
                  demonstrateDisabledReason={demonstrateDisabledReason}
                  onDemonstrate={
                    canDemonstrate
                      ? () => {
                          const target = buildDemonstrationTarget();
                          if (!target) {
                            toast({
                              variant: "destructive",
                              title: "Can't demonstrate this block",
                              description:
                                "Skyvern couldn't find where this block sits in the agent. Save the agent and try again.",
                            });
                            return;
                          }
                          setDemonstrationTarget(target);
                        }
                      : undefined
                  }
                  duplicateDisabledReason={duplicateDisabledReason}
                  isDuplicable={
                    !isReadOnlyScope && Boolean(duplicateNodeCallback)
                  }
                  isCanvasLocked={isCanvasLocked}
                  onDuplicate={
                    isReadOnlyScope || !duplicateNodeCallback
                      ? undefined
                      : () => {
                          duplicateNodeCallback(nodeId);
                        }
                  }
                  onDelete={() => {
                    requestDeleteNodeCallback(nodeId, blockLabel);
                  }}
                />
              </div>
            </div>
          )}
        </div>
      </header>

      {blockReview ? <ReviewBlockChanges review={blockReview} /> : null}

      {runDialogs}
    </>
  );
}

export { NodeHeader };
