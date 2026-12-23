import { useFeatureFlag } from "@/hooks/useFeatureFlag";
import {
  DISABLE_LEGACY_ENGINES_FLAG,
  WORKFLOW_INTEGRATION_UPDATES_ENABLED_FLAG,
} from "@/util/featureFlags";
import { useActiveOrgId } from "@/store/ActiveOrgContext";
import { useWorkflowDocEditorFlag } from "@/hooks/useWorkflowDocEditorFlag";
import { useWorkflowPresentationStore } from "@/store/WorkflowPresentationStore";
import { WorkflowDocEditor } from "./doc/WorkflowDocEditor";
import { useDocImageUploadScope } from "./doc/docImageUploads";
import { useWorkflowHistoryAccessStore } from "@/store/WorkflowHistoryAccessStore";
import {
  useWorkflowHasChangesStore,
  useWorkflowSave,
  type WorkflowSaveData,
} from "@/store/WorkflowHasChangesStore";
import { usePostHog } from "posthog-js/react";
import { LogoMinimized } from "@/components/LogoMinimized";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { useOnChange } from "@/hooks/useOnChange";
import {
  flushBufferedEditorEdits,
  subscribeToBufferedEdits,
} from "@/hooks/useDeferredLockedEdit";
import { cn } from "@/util/utils";
import { useShouldNotifyWhenClosingTab } from "@/hooks/useShouldNotifyWhenClosingTab";
import { BlockActionContext } from "@/store/BlockActionContext";
import { useDebugStore } from "@/store/useDebugStore";

import { useWorkflowPanelStore } from "@/store/WorkflowPanelStore";
import {
  selectEditorMutationLocked,
  commitYamlDraft,
  refuseMutationDuringYamlCommit,
  selectSaveLockReason,
  filterWorkflowChanges,
  isWorkflowMutation,
  isLockedByOther,
  subscribeToYamlDraftChanges,
  useWorkflowYamlEditorStore,
} from "@/store/WorkflowYamlEditorStore";
import { useWorkflowParametersStore } from "@/store/WorkflowParametersStore";
import { useWorkflowSettingsStore } from "@/store/WorkflowSettingsStore";
import { useWorkflowTitleStore } from "@/store/WorkflowTitleStore";
import { useWorkflowSnapshotStore } from "@/store/WorkflowSnapshotStore";
import { ReloadIcon } from "@radix-ui/react-icons";
import {
  DndContext,
  DragOverlay,
  closestCenter,
  type DragEndEvent,
  type DragOverEvent,
  type DragStartEvent,
} from "@dnd-kit/core";
import {
  Background,
  BackgroundVariant,
  Controls,
  Edge,
  PanOnScrollMode,
  ReactFlow,
  Viewport,
  getNodesBounds,
  useNodesInitialized,
  useReactFlow,
  NodeChange,
  NodeDimensionChange,
  EdgeChange,
} from "@xyflow/react";
import "@xyflow/react/dist/style.css";
import { nanoid } from "nanoid";
import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { useDebouncedCallback } from "use-debounce";
import { useBlocker, useParams } from "react-router-dom";
import {
  debuggableWorkflowBlockTypes,
  WorkflowApiResponse,
  WorkflowEditorParameterTypes,
  WorkflowParameterTypes,
} from "../types/workflowTypes";
import {
  BitwardenCreditCardDataParameterYAML,
  BitwardenLoginCredentialParameterYAML,
  BitwardenSensitiveInformationParameterYAML,
  ContextParameterYAML,
  CredentialParameterYAML,
  OnePasswordCredentialParameterYAML,
  AzureVaultCredentialParameterYAML,
  WorkflowParameterYAML,
} from "../types/workflowYamlTypes";
import {
  BITWARDEN_CLIENT_ID_AWS_SECRET_KEY,
  BITWARDEN_CLIENT_SECRET_AWS_SECRET_KEY,
  BITWARDEN_MASTER_PASSWORD_AWS_SECRET_KEY,
} from "./constants";
import { edgeTypes } from "./edges";
import {
  AppNode,
  isWorkflowBlockNode,
  nodeTypes,
  WorkflowBlockNode,
} from "./nodes";
import { GlobalCollapseControl } from "./collapse/GlobalCollapseControl";
import { useRequiredAttemptStore } from "./nodes/useRequiredAttemptStore";
import {
  isBlockCollapsedAt,
  useNodeCollapseStore,
} from "./collapse/useNodeCollapseStore";
import { isHeightCollapseAnimation } from "./collapse/collapseRelayoutAnimations";
import {
  centeredNodeViewport,
  entryWidthFitViewport,
  isMeaningfulPaneResize,
  isViewportStranded,
  PANE_FIT_DEBOUNCE_MS,
  paneRecenterViewport,
  paneRefitDuration,
  relayoutDriftCorrection,
  START_ANCHOR_MIN_ZOOM,
} from "./paneFit";
import { useBlockerExit } from "./useBlockerExit";
import { changesIncludeWorkflowEdit } from "./workflowEditChanges";
import { useEmberActionStore } from "@/store/useEmberActionStore";
import { WorkflowScopeContext } from "./WorkflowScopeContext";
import { FitViewControl } from "./controls/FitViewControl";
import { FlowJumpControls } from "./controls/FlowJumpControls";
import { RedoControl } from "./controls/RedoControl";
import { ToggleInteractivityControl } from "./controls/ToggleInteractivityControl";
import { UndoControl } from "./controls/UndoControl";
import { ZoomInControl } from "./controls/ZoomInControl";
import { ZoomOutControl } from "./controls/ZoomOutControl";
import { blockTypeFromNode } from "./nodes/blockTypeFromNode";
import { OPEN_WORKFLOW_SETTINGS_EVENT } from "./nodes/StartNode/types";
import { useLocateBlockStore } from "./runValidation/useLocateBlockStore";
import {
  ParametersState,
  parameterIsSkyvernCredential,
  parameterIsOnePasswordCredential,
  parameterIsBitwardenCredential,
  parameterIsAzureVaultCredential,
} from "./types";
import { skyvernCredentialToParameterYAML } from "./utils";
import "./reactFlowOverrideStyles.css";
import {
  blockDeleteTarget,
  convertEchoParameters,
  createNode,
  descendants,
  generateNodeLabel,
  getOrderedChildrenBlocks,
  getWorkflowBlocks,
  getWorkflowSettings,
  keepUneditedBlockFields,
  layout,
  removeJinjaReferenceFromNodes,
  removeKeyFromNodesParameterKeys,
  upgradeWorkflowDefinitionToVersionTwo,
  getWorkflowErrors,
} from "./workflowEditorUtils";
import { summarizeWorkflowChanges } from "./workflowChangesSummary";
import { WorkflowChangesList } from "./WorkflowChangesList";
import {
  createDimensionConvergenceState,
  processDimensionChanges,
  resetDimensionConvergence,
} from "./dimensionConvergence";
import { useCanvasSelectionSync } from "./hooks/useCanvasSelectionSync";
import { toast } from "@/components/ui/use-toast";
import { useAutoPan } from "./useAutoPan";
import { useAutoGenerateWorkflowTitle } from "../hooks/useAutoGenerateWorkflowTitle";
import { useResolveDefaultGoogleSheetsCredential } from "./hooks/useResolveDefaultGoogleSheetsCredential";
import { SortableBlockScope } from "./sortable/SortableBlockScope";
import {
  TOP_LEVEL_SCOPE,
  collectConditionalBranchScopes,
  collectLoopScopes,
  getOrderedBlockIdsAtScope,
  getScopeKey,
  type SortableBlockScopeDescriptor,
} from "./sortable/scope";
import { classifyBlockDrop } from "./sortable/rewire";
import { findForwardReferenceViolations } from "./sortable/forwardRefs";
import { findFinallyBlockNodeId } from "./sortable/finallyBlockGate";
import { useDndDragActivityStore } from "./sortable/dndDragActivity";
import {
  isDragGatedByMode,
  type DragModeGateInputs,
} from "./sortable/dragModeGate";
import { showDropBlockedToast } from "./sortable/dropBlockedToast";
import { useDragSensors } from "./sortable/dragSensors";
import { createScopeAwareKeyboardCoordinates } from "./sortable/scopeAwareKeyboardCoordinates";
import { DropPositionIndicator } from "./sortable/DropPositionIndicator";
import {
  deriveDropIndicator,
  type DropIndicatorState,
} from "./sortable/dropIndicator";
import {
  SCREEN_READER_INSTRUCTIONS,
  buildDragAnnouncements,
} from "./sortable/dragAnnouncements";
import { PoliteDndLiveRegionPolicy } from "./sortable/dragLiveRegionPolicy";
import { useIsCanvasLocked } from "./controls/useIsCanvasLocked";
import { BlockConfigSidebar } from "./panels/BlockConfigSidebar";
import { STUDIO_EMBER_TRANSITION_MS } from "../studio/constants";
import {
  beginFocusGeneration,
  blockJumpDuration,
  collectBlockSearchTargets,
  focusBlockTarget,
  invalidateFocusGeneration,
  type FocusFraming,
  waitForNodeSettle,
} from "../studio/blockSearch";
import { useWorkflowBlockSearchStore } from "@/store/WorkflowBlockSearchStore";
import { duplicateBlockBelow } from "./workflowDuplicate";
import { getDocNotesByNodeId } from "./doc/buildDocTree";
import { WorkflowNoteReadersProvider } from "./WorkflowNoteReadersProvider";
import { isComputerUseNode } from "./nodes/ComputerUseNode/types";

const EMPTY_NOTE_READERS: ReadonlyMap<string, Array<string>> = new Map();

// Dragging replaces the nodes array on every pointer move but keeps each node's data, so the note
// projection (and every node reading it) is rebuilt only when something other than a position changes.
function useIgnoringNodePositions(nodes: AppNode[]): AppNode[] {
  const previous = useRef(nodes);
  const same =
    previous.current.length === nodes.length &&
    previous.current.every((node, index) => {
      const next = nodes[index]!;
      return (
        node.id === next.id &&
        node.type === next.type &&
        node.parentId === next.parentId &&
        node.data === next.data
      );
    });
  if (!same) previous.current = nodes;
  return previous.current;
}

// Grace period after nodesInitialized before we start tracking changes.
// Allows mount-time effects (ResizeObserver, visibility toggling) to settle.
// Async API calls (e.g. WorkflowTriggerNode title hydration) are separately
// protected by beginInternalUpdate/endInternalUpdate guards, so this timeout
// only needs to cover synchronous mount-time effects.
const INITIAL_LOAD_SETTLE_MS = 500;
const PRESENTATION_LAYOUT_SETTLE_MS = 50;

// Max gap between a user gesture and the draft change it caused for that change
// to count as a user edit (vs. post-load materialization like login autofill).
// Biased large so a real edit is never misread as materialization; the cost is
// that an autofill landing within this window of a gesture can still read as a
// phantom (the broad autofill-on-mount case is tracked as a follow-up).
const USER_EDIT_GESTURE_WINDOW_MS = 250;

// The Ember lock refuses edits, not presentation, so layout may still move nodes under it.
const selectEmberOnlyLock = (
  state: ReturnType<typeof useWorkflowYamlEditorStore.getState>,
) => state.lockKind === "ember";

function isEmberOnlyLock(): boolean {
  return selectEmberOnlyLock(useWorkflowYamlEditorStore.getState());
}

function canLayoutUnderLock(): boolean {
  return !isLockedByOther() || isEmberOnlyLock();
}

function convertToParametersYAML(
  parameters: ParametersState,
): Array<
  | WorkflowParameterYAML
  | BitwardenLoginCredentialParameterYAML
  | ContextParameterYAML
  | BitwardenSensitiveInformationParameterYAML
  | BitwardenCreditCardDataParameterYAML
  | OnePasswordCredentialParameterYAML
  | AzureVaultCredentialParameterYAML
  | CredentialParameterYAML
> {
  return parameters
    .map(
      (
        parameter: ParametersState[number],
      ):
        | WorkflowParameterYAML
        | BitwardenLoginCredentialParameterYAML
        | ContextParameterYAML
        | BitwardenSensitiveInformationParameterYAML
        | BitwardenCreditCardDataParameterYAML
        | OnePasswordCredentialParameterYAML
        | AzureVaultCredentialParameterYAML
        | CredentialParameterYAML
        | undefined => {
        if (parameter.parameterType === WorkflowEditorParameterTypes.Workflow) {
          // Convert boolean default values to strings for backend
          let defaultValue = parameter.defaultValue;
          if (
            parameter.dataType === "boolean" &&
            typeof parameter.defaultValue === "boolean"
          ) {
            defaultValue = String(parameter.defaultValue);
          }
          if (
            (parameter.dataType === "integer" ||
              parameter.dataType === "float") &&
            (typeof parameter.defaultValue === "number" ||
              typeof parameter.defaultValue === "string")
          ) {
            defaultValue =
              parameter.defaultValue === null
                ? parameter.defaultValue
                : String(parameter.defaultValue);
          }

          return {
            parameter_type: WorkflowParameterTypes.Workflow,
            key: parameter.key,
            description: parameter.description || null,
            workflow_parameter_type: parameter.dataType,
            ...(parameter.defaultValue === null
              ? {}
              : { default_value: defaultValue }),
            ...(parameter.sensitivity
              ? { sensitivity: parameter.sensitivity }
              : {}),
          };
        } else if (
          parameter.parameterType === WorkflowEditorParameterTypes.Context
        ) {
          return {
            parameter_type: WorkflowParameterTypes.Context,
            key: parameter.key,
            description: parameter.description || null,
            source_parameter_key: parameter.sourceParameterKey,
          };
        } else if (
          parameter.parameterType === WorkflowEditorParameterTypes.Secret
        ) {
          return {
            parameter_type:
              WorkflowParameterTypes.Bitwarden_Sensitive_Information,
            key: parameter.key,
            bitwarden_identity_key: parameter.identityKey,
            bitwarden_identity_fields: parameter.identityFields,
            description: parameter.description || null,
            bitwarden_collection_id: parameter.collectionId,
            bitwarden_client_id_aws_secret_key:
              BITWARDEN_CLIENT_ID_AWS_SECRET_KEY,
            bitwarden_client_secret_aws_secret_key:
              BITWARDEN_CLIENT_SECRET_AWS_SECRET_KEY,
            bitwarden_master_password_aws_secret_key:
              BITWARDEN_MASTER_PASSWORD_AWS_SECRET_KEY,
          };
        } else if (
          parameter.parameterType ===
          WorkflowEditorParameterTypes.CreditCardData
        ) {
          return {
            parameter_type: WorkflowParameterTypes.Bitwarden_Credit_Card_Data,
            key: parameter.key,
            description: parameter.description || null,
            bitwarden_item_id: parameter.itemId,
            bitwarden_collection_id: parameter.collectionId,
            bitwarden_client_id_aws_secret_key:
              BITWARDEN_CLIENT_ID_AWS_SECRET_KEY,
            bitwarden_client_secret_aws_secret_key:
              BITWARDEN_CLIENT_SECRET_AWS_SECRET_KEY,
            bitwarden_master_password_aws_secret_key:
              BITWARDEN_MASTER_PASSWORD_AWS_SECRET_KEY,
          };
        } else {
          if (parameterIsBitwardenCredential(parameter)) {
            return {
              parameter_type: WorkflowParameterTypes.Bitwarden_Login_Credential,
              key: parameter.key,
              description: parameter.description || null,
              bitwarden_collection_id: parameter.collectionId,
              bitwarden_item_id: parameter.itemId,
              url_parameter_key: parameter.urlParameterKey,
              bitwarden_client_id_aws_secret_key:
                BITWARDEN_CLIENT_ID_AWS_SECRET_KEY,
              bitwarden_client_secret_aws_secret_key:
                BITWARDEN_CLIENT_SECRET_AWS_SECRET_KEY,
              bitwarden_master_password_aws_secret_key:
                BITWARDEN_MASTER_PASSWORD_AWS_SECRET_KEY,
            };
          } else if (parameterIsSkyvernCredential(parameter)) {
            return skyvernCredentialToParameterYAML(parameter);
          } else if (parameterIsOnePasswordCredential(parameter)) {
            return {
              parameter_type: WorkflowParameterTypes.OnePassword,
              key: parameter.key,
              description: parameter.description || null,
              vault_id: parameter.vaultId,
              item_id: parameter.itemId,
              totp_field_name: parameter.totpFieldName || null,
            };
          } else if (parameterIsAzureVaultCredential(parameter)) {
            return {
              parameter_type: WorkflowParameterTypes.Azure_Vault_Credential,
              key: parameter.key,
              description: parameter.description || null,
              vault_name: parameter.vaultName,
              username_key: parameter.usernameKey,
              password_key: parameter.passwordKey,
              totp_secret_key: parameter.totpSecretKey,
            };
          }
        }
        return undefined;
      },
    )
    .filter(
      (
        param:
          | WorkflowParameterYAML
          | BitwardenLoginCredentialParameterYAML
          | ContextParameterYAML
          | BitwardenSensitiveInformationParameterYAML
          | BitwardenCreditCardDataParameterYAML
          | OnePasswordCredentialParameterYAML
          | AzureVaultCredentialParameterYAML
          | CredentialParameterYAML
          | undefined,
      ): param is
        | WorkflowParameterYAML
        | BitwardenLoginCredentialParameterYAML
        | ContextParameterYAML
        | BitwardenSensitiveInformationParameterYAML
        | BitwardenCreditCardDataParameterYAML
        | OnePasswordCredentialParameterYAML
        | AzureVaultCredentialParameterYAML
        | CredentialParameterYAML => param !== undefined,
    );
}

type Props = {
  hideBackground?: boolean;
  showZoomControls?: boolean;
  // Render the canvas as a read-only viewer (no controls, no
  // selection-driven sidebar). Used by WorkflowComparisonPanel for the
  // history/Ember diff canvas.
  readOnly?: boolean;
  nodes: Array<AppNode>;
  edges: Array<Edge>;
  setNodes: (
    nodes: Array<AppNode> | ((current: Array<AppNode>) => Array<AppNode>),
  ) => void;
  setEdges: (edges: Array<Edge>) => void;
  onNodesChange: (changes: Array<NodeChange<AppNode>>) => void;
  onEdgesChange: (changes: Array<EdgeChange>) => void;
  initialTitle: string;
  workflow: WorkflowApiResponse;
  parameterBaseline?: WorkflowApiResponse["workflow_definition"]["parameters"];
  onDebuggableBlockCountChange?: (count: number) => void;
  onMouseDownCapture?: () => void;
  zIndex?: number;
  // Counter that the parent bumps to force a re-layout (e.g. on container
  // resize). Treated as a trigger, not an event handler.
  containerResizeTrigger?: number;
  // Counter bumped by `useWorkflowHistory.applySnapshot` on every undo/redo.
  // Forces a fresh `doLayout` pass against the restored nodes/edges so
  // expand/collapse state doesn't land at positions cached from the prior
  // container layout (snapshot strips `measured`, so the dimension-change
  // re-layout path can race the new render).
  historyApplyTrigger?: number;
  onRequestDeleteNode?: (
    nodeId: string,
    nodeLabel: string,
    confirmCallback: () => void,
  ) => void;
  // Supplied by Workspace: invoke from within the same event
  // handler as an atomic composite mutation so it lands as a single undo
  // step. The canvas-only consumers that use FlowRenderer without the
  // history hook (e.g. WorkflowComparisonPanel) leave this undefined and
  // the reorder path no-ops the capture call.
  captureHistoryImmediately?: () => void;
  // Supplied by Workspace so the docked Block Library inside
  // BlockConfigSidebar can append a node. Read-only canvases
  // (comparison) leave this undefined.
  onAddNode?: (
    props: import("./Workspace").AddNodeProps,
  ) => string | undefined | void;
  // Fires on every layout-phase transition. Workspace uses this to gate
  // expensive sibling mounts (live browser stream, Ember transcripts) on the
  // canvas being settled, so the initial Dagre + fade-in pass owns the
  // main thread without competing work.
  onLayoutPhaseChange?: (
    phase: "pre-layout" | "initial-load" | "ready",
  ) => void;
  // Width of a left-side panel (the studio Ember column) the canvas sits right
  // of; the chain shifts left by half of it to read as page-centered, not pane.
  centerOffsetX?: number;
  // Embedded in the studio shell: aligns the block-config sidebar's top/bottom
  // edges with the Ember column instead of the legacy header offsets.
  embedded?: boolean;
  // Studio pane-layout key (open set + committed divider widths); a change
  // recenters the canvas once the layout settles.
  paneLayoutKey?: string;
  // A new Studio visit can reuse this mounted canvas.
  paneEntryKey?: number;
};

function FlowRenderer({
  hideBackground = false,
  showZoomControls = true,
  readOnly = false,
  nodes,
  edges,
  setNodes,
  setEdges,
  onNodesChange,
  onEdgesChange,
  initialTitle,
  workflow,
  parameterBaseline = workflow.workflow_definition.parameters,
  onDebuggableBlockCountChange,
  onMouseDownCapture,
  zIndex,
  containerResizeTrigger,
  historyApplyTrigger,
  onRequestDeleteNode,
  captureHistoryImmediately,
  onAddNode,
  onLayoutPhaseChange,
  centerOffsetX = 0,
  embedded = false,
  paneLayoutKey,
  paneEntryKey,
}: Props) {
  const docEnabled = useWorkflowDocEditorFlag();
  const presentation = useWorkflowPresentationStore(
    (state) => state.presentation,
  );
  const presentationWorkflowId = useWorkflowPresentationStore(
    (state) => state.workflowPermanentId,
  );
  const yamlActive = useWorkflowYamlEditorStore((state) => state.active);
  const graphEditable = nodes.some(
    (node) => node.type === "start" && !node.parentId && node.data.editable,
  );
  const showDoc =
    embedded &&
    !readOnly &&
    docEnabled &&
    presentation === "doc" &&
    presentationWorkflowId === workflow.workflow_permanent_id &&
    graphEditable &&
    !yamlActive;
  useDocImageUploadScope(
    workflow.workflow_permanent_id,
    embedded && !readOnly && docEnabled,
  );
  const editorFinallyBlockLabel = useWorkflowSettingsStore(
    (state) => state.finallyBlockLabel,
  );
  // A read-only canvas shows its own version, whose finally block may differ from the one being edited.
  const finallyBlockLabel = readOnly
    ? (workflow.workflow_definition.finally_block_label ?? null)
    : editorFinallyBlockLabel;
  const noteNodes = useIgnoringNodePositions(nodes);
  const noteReaders = useMemo(
    () =>
      docEnabled
        ? getDocNotesByNodeId(noteNodes, edges, finallyBlockLabel)
        : EMPTY_NOTE_READERS,
    [docEnabled, noteNodes, edges, finallyBlockLabel],
  );
  useEffect(() => {
    if (embedded && !readOnly) {
      useWorkflowPresentationStore
        .getState()
        .syncScope(workflow.workflow_permanent_id, docEnabled);
    }
  }, [embedded, readOnly, workflow.workflow_permanent_id, docEnabled]);
  const { blockLabel: targettedBlockLabel } = useParams();
  const reactFlowInstance = useReactFlow();
  const activeOrgId = useActiveOrgId();
  const integrationUpdatesEnabled =
    useFeatureFlag(WORKFLOW_INTEGRATION_UPDATES_ENABLED_FLAG) === true;
  const legacyEnginesDisabled =
    useFeatureFlag(DISABLE_LEGACY_ENGINES_FLAG) === true;
  const postHog = usePostHog();
  const debugStore = useDebugStore();
  const isCanvasLocked = useIsCanvasLocked();
  const hydrationLocked = useWorkflowYamlEditorStore(
    selectEditorMutationLocked,
  );
  const emberOnlyLock = useWorkflowYamlEditorStore(selectEmberOnlyLock);
  const { title, description, initializeTitle, initializeDescription } =
    useWorkflowTitleStore();
  const parameters = useWorkflowParametersStore((state) => state.parameters);
  const nodesInitialized = useNodesInitialized();
  const [shouldConstrainPan, setShouldConstrainPan] = useState(false);
  const setSelectedBlockId = useWorkflowPanelStore(
    (state) => state.setSelectedBlockId,
  );
  const selectedBlockId = useWorkflowPanelStore(
    (state) => state.selectedBlockId,
  );

  // Escape clears the canvas selection. The listener is mounted
  // on the FlowRenderer because that scopes the global keydown to the
  // editor view; the WorkflowEditor route is the only mount point for it.
  // Read-only canvases (WorkflowComparisonPanel) skip the listener
  // entirely so an Escape press to dismiss compare/Ember UI cannot
  // mutate the main editor's shared selection store.
  useEffect(() => {
    if (readOnly || showDoc) return;
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key !== "Escape") {
        return;
      }
      setSelectedBlockId(null);
    };
    window.addEventListener("keydown", handleKeyDown);
    return () => {
      window.removeEventListener("keydown", handleKeyDown);
    };
  }, [setSelectedBlockId, readOnly, showDoc]);

  // Programmatic viewport changes (e.g. `fitView`) animate via `setViewport`,
  // which fires `onMove`. Without this gate, `constrainPan` would clamp every
  // animation frame back to the lock and cancel the in-flight fit. Set
  // before invoking the API and cleared after the animation duration.
  const fitViewInProgressRef = useRef(false);

  // Last wheel/pointer/keyboard-zoom touch on the canvas; a pane-layout
  // recenter yields to any interaction newer than the layout change.
  const lastCanvasInteractionAtRef = useRef(0);

  const runFitView = useCallback(
    (options?: { maxZoom?: number; duration?: number }) => {
      const duration = options?.duration ?? 300;
      fitViewInProgressRef.current = true;
      reactFlowInstance.fitView({
        maxZoom: options?.maxZoom ?? 1,
        duration,
      });
      // fitView centers on the editor pane (right of the Ember panel); once it
      // settles, nudge left by half the panel so it reads as page-centered.
      if (centerOffsetX > 0) {
        window.setTimeout(() => {
          const vp = reactFlowInstance.getViewport();
          reactFlowInstance.setViewport({
            x: vp.x - centerOffsetX / 2,
            y: vp.y,
            zoom: vp.zoom,
          });
        }, duration + 10);
      }
      // Small safety buffer so a frame near the tail of the animation cannot
      // re-enter `constrainPan` before the final viewport lands.
      window.setTimeout(() => {
        fitViewInProgressRef.current = false;
      }, duration + 50);
    },
    [reactFlowInstance, centerOffsetX],
  );

  // Keep a ref so the keyboard handler can pick up the latest closure without
  // adding `runFitView` to its useEffect deps (which would re-bind the global
  // listener on every reactFlowInstance identity change).
  const runFitViewRef = useRef(runFitView);
  runFitViewRef.current = runFitView;

  // React Flow's viewport is in canvas coords, so an Ember collapse/expand
  // would slide the chain by the column-width delta. The column animates over
  // STUDIO_EMBER_TRANSITION_MS, so a one-shot counter-translate jumps the
  // canvas by the full delta and drifts back. Instead, track the editor pane's
  // real left edge every frame for the transition's duration and counter the
  // measured movement, keeping the chain screen-pinned while the column slides.
  const prevCenterOffsetRef = useRef(centerOffsetX);
  const viewportCorrectionRafRef = useRef<number | null>(null);
  useLayoutEffect(() => {
    const delta = centerOffsetX - prevCenterOffsetRef.current;
    prevCenterOffsetRef.current = centerOffsetX;
    if (delta === 0) {
      return;
    }
    if (viewportCorrectionRafRef.current !== null) {
      cancelAnimationFrame(viewportCorrectionRafRef.current);
      viewportCorrectionRafRef.current = null;
    }

    const startX = reactFlowInstance.getViewport().x;
    // Instant fallback (the prior behavior) when the canvas isn't painting,
    // e.g. the editor tab is hidden — the slide isn't visible there, and this
    // lands on the same final viewport the animated path converges to.
    const applyFinalCorrection = () => {
      const vp = reactFlowInstance.getViewport();
      reactFlowInstance.setViewport({
        x: startX - delta,
        y: vp.y,
        zoom: vp.zoom,
      });
    };

    const el = editorElementRef.current;
    const startRect = el?.getBoundingClientRect();
    if (!el || !startRect || startRect.width === 0) {
      applyFinalCorrection();
      return;
    }

    const startLeft = startRect.left;
    const startTime = performance.now();
    // Suppress constrainPan (debug mode) for the animation so it can't clamp x
    // back mid-flight, mirroring the runFitView guard.
    fitViewInProgressRef.current = true;

    const step = () => {
      const rect = editorElementRef.current?.getBoundingClientRect();
      if (!rect || rect.width === 0) {
        applyFinalCorrection();
        fitViewInProgressRef.current = false;
        viewportCorrectionRafRef.current = null;
        return;
      }
      const vp = reactFlowInstance.getViewport();
      reactFlowInstance.setViewport({
        x: startX - (rect.left - startLeft),
        y: vp.y,
        zoom: vp.zoom,
      });
      if (performance.now() - startTime >= STUDIO_EMBER_TRANSITION_MS) {
        // Snap to the exact final viewport so CSS/RAF cadence drift can't leave
        // a sub-pixel gap from the measured per-frame correction.
        applyFinalCorrection();
        fitViewInProgressRef.current = false;
        viewportCorrectionRafRef.current = null;
        return;
      }
      viewportCorrectionRafRef.current = requestAnimationFrame(step);
    };
    viewportCorrectionRafRef.current = requestAnimationFrame(step);

    return () => {
      if (viewportCorrectionRafRef.current !== null) {
        cancelAnimationFrame(viewportCorrectionRafRef.current);
        viewportCorrectionRafRef.current = null;
        fitViewInProgressRef.current = false;
      }
    };
  }, [centerOffsetX, reactFlowInstance]);

  // Canvas zoom + fit-view keyboard shortcuts. Gated to non-read-only
  // canvases for the same reason as the Escape handler above. Skip when
  // the user is typing in any text field so Cmd+- in a textarea still
  // moves the caret instead of zooming the canvas.
  useEffect(() => {
    if (readOnly || showDoc) return;
    const isInsideEditableField = (target: EventTarget | null): boolean => {
      if (!(target instanceof HTMLElement)) return false;
      const tag = target.tagName;
      if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") {
        return true;
      }
      return target.isContentEditable;
    };
    const handleKeyDown = (event: KeyboardEvent) => {
      if (isInsideEditableField(event.target)) return;
      const meta = event.metaKey || event.ctrlKey;
      if (event.shiftKey && (event.key === "!" || event.key === "1")) {
        event.preventDefault();
        lastCanvasInteractionAtRef.current = Date.now();
        runFitViewRef.current?.();
        return;
      }
      if (meta && (event.key === "=" || event.key === "+")) {
        event.preventDefault();
        lastCanvasInteractionAtRef.current = Date.now();
        reactFlowInstance.zoomIn({ duration: 200 });
        return;
      }
      if (meta && (event.key === "-" || event.key === "_")) {
        event.preventDefault();
        lastCanvasInteractionAtRef.current = Date.now();
        reactFlowInstance.zoomOut({ duration: 200 });
        return;
      }
    };
    window.addEventListener("keydown", handleKeyDown);
    return () => {
      window.removeEventListener("keydown", handleKeyDown);
    };
  }, [reactFlowInstance, readOnly, showDoc]);

  useCanvasSelectionSync(selectedBlockId);

  // Track layout phase for animation control:
  // "pre-layout" = nodes hidden while Dagre hasn't computed positions yet
  // "initial-load" = nodes fading in at their final positions (no position transition)
  // "ready" = normal operation with position transitions enabled
  // The 350ms timeout is coupled with the CSS fade-in duration (300ms) in reactFlowOverrideStyles.css
  const [layoutPhase, setLayoutPhase] = useState<
    "pre-layout" | "initial-load" | "ready"
  >("pre-layout");
  // Mirror layoutPhase out to any opt-in parent (e.g. Workspace) without
  // adding it to the deps of every nearby effect. Fires on each transition
  // so consumers can flip "ready" mounts in one place.
  useEffect(() => {
    onLayoutPhaseChange?.(layoutPhase);
  }, [layoutPhase, onLayoutPhaseChange]);
  const hasCompletedInitialLoad = useRef(false);
  const fadeTimerRef = useRef<ReturnType<typeof setTimeout>>();
  const flowIsConstrained = debugStore.isDebugMode;

  // Track if this is the initial load to prevent false "unsaved changes" detection
  const isInitialLoadRef = useRef(true);

  // Track if we're currently in a layout operation to prevent infinite loops
  const isLayoutingRef = useRef(false);
  const relayoutAfterLayoutingRef = useRef(false);

  // An expand schedules its container effect before FlowRenderer sees the
  // header-resized event. Keep search settling blocked through that gap and
  // the event handler's 10ms timer; the debounce's own isPending() covers the
  // remainder once it is invoked.
  const collapseRelayoutBeforeDebounceRef = useRef(false);

  // Bounds the dimension->layout feedback cycle (React error #185) when a
  // ResizeObserver oscillation re-arms layout faster than the rAF guard resets.
  const dimensionConvergenceRef = useRef(createDimensionConvergenceState());

  // Ensures the targeted-block status-row relayout runs once per focus.
  const lastLaidOutTargetLabelRef = useRef<string | undefined>(undefined);

  useEffect(() => {
    if (nodesInitialized) {
      setShouldConstrainPan(true);
      // Delay marking initial load as complete to allow mount-time effects
      // (ResizeObserver, async data fetches, visibility toggling) to settle
      // before we start tracking changes. Must be long enough for async
      // effects but short enough that users won't notice.
      const timer = setTimeout(() => {
        isInitialLoadRef.current = false;
      }, INITIAL_LOAD_SETTLE_MS);
      return () => clearTimeout(timer);
    }
  }, [nodesInitialized]);

  useEffect(() => {
    // The title store is shared with the editor view's save data builder.
    // In read-only / comparison renders the title from a historical version
    // would otherwise overwrite the live editor title and the next user
    // save would persist that stale comparison title.
    if (readOnly || hydrationLocked) return;
    initializeTitle(initialTitle, workflow.workflow_permanent_id);
  }, [
    initialTitle,
    workflow.workflow_permanent_id,
    initializeTitle,
    readOnly,
    hydrationLocked,
  ]);

  useEffect(() => {
    if (readOnly || hydrationLocked) return;
    initializeDescription(workflow.workflow_permanent_id, workflow.description);
  }, [
    workflow.workflow_permanent_id,
    workflow.description,
    initializeDescription,
    readOnly,
    hydrationLocked,
  ]);

  const workflowChangesStore = useWorkflowHasChangesStore();
  const setGetSaveDataRef = useRef(workflowChangesStore.setGetSaveData);
  setGetSaveDataRef.current = workflowChangesStore.setGetSaveData;
  const saveWorkflow = useWorkflowSave({ status: "published" });
  const saveLockReason = useWorkflowYamlEditorStore(selectSaveLockReason);
  const leaveSaveReason =
    workflowChangesStore.saveBlockedReason || saveLockReason;
  useShouldNotifyWhenClosingTab(!readOnly && workflowChangesStore.hasChanges);
  const pendingGoalChanges = useEmberActionStore(
    (state) => state.pendingGoalChanges,
  );
  const blocker = useBlocker(({ currentLocation, nextLocation }) => {
    if (readOnly || nextLocation.pathname === currentLocation.pathname) {
      return false;
    }
    // A Goal change can be saved without being applied (API writes, or a proposal accepted for
    // another block), so Run has to ask even when nothing is unsaved.
    return (
      workflowChangesStore.hasChanges ||
      (pendingGoalChanges.length > 0 &&
        nextLocation.pathname ===
          `/agents/${workflow.workflow_permanent_id}/run`)
    );
  });
  const blockerExit = useBlockerExit(blocker);
  const unsavedResolutionCapturedRef = useRef(false);

  useEffect(() => {
    if (blocker.state === "blocked") {
      unsavedResolutionCapturedRef.current = false;
    }
  }, [blocker.state]);

  const emailProviderBlocks =
    useFeatureFlag(WORKFLOW_INTEGRATION_UPDATES_ENABLED_FLAG) === true;
  const captureUnsavedResolution = (
    choice: "stay" | "discard" | "save" | "apply_goal",
  ) => {
    if (unsavedResolutionCapturedRef.current) {
      return;
    }
    unsavedResolutionCapturedRef.current = true;
    postHog.capture("builder.unsaved_changes.resolved", {
      org_id: workflow.organization_id,
      workflow_permanent_id: workflow.workflow_permanent_id,
      choice,
    });
  };
  const applyPendingGoalChanges = useEmberActionStore(
    (state) => state.applyPendingGoalChanges,
  );

  // Studio-only: list what changed inside the leave/run unsaved-changes modal.
  // Memoized on the blocked state so it runs once when the modal opens (the
  // canvas is behind the modal and can't be edited). Legacy /edit keeps the
  // modal unchanged (embedded gate).
  const isNavBlocked = blocker.state === "blocked";
  const unsavedChangeSummary = useMemo(() => {
    if (!embedded || !isNavBlocked) {
      return [];
    }
    try {
      const saveData = useWorkflowHasChangesStore.getState().getSaveData();
      const snapshot = useWorkflowSnapshotStore.getState().snapshot;
      return saveData
        ? summarizeWorkflowChanges(saveData, snapshot, emailProviderBlocks)
        : [];
    } catch (error) {
      console.error("Failed to summarize workflow changes", error);
      return [];
    }
  }, [embedded, isNavBlocked, emailProviderBlocks]);

  const pendingLayoutRef = useRef(false);
  const layoutGuardTimerRef = useRef<number | null>(null);
  useEffect(() => {
    const releaseLayoutGuard = () => {
      if (layoutGuardTimerRef.current !== null) {
        window.clearTimeout(layoutGuardTimerRef.current);
        layoutGuardTimerRef.current = null;
        useWorkflowHasChangesStore.getState().endInternalUpdate();
      }
    };
    // Released synchronously on unlock so the user's first edit is not absorbed as layout drift.
    const unsubscribe = useWorkflowYamlEditorStore.subscribe(
      (state, previous) => {
        if (selectEmberOnlyLock(previous) && !selectEmberOnlyLock(state)) {
          releaseLayoutGuard();
        }
      },
    );
    return () => {
      unsubscribe();
      releaseLayoutGuard();
    };
  }, []);
  // `presentation` callers lay out the graph as it stands; the rest pass an edited graph and stay refused under a lock.
  const doLayout = useCallback(
    (nodes: Array<AppNode>, edges: Array<Edge>, presentation = false) => {
      if (presentation && isLockedByOther() && isEmberOnlyLock()) {
        const layoutedElements = layout(nodes, edges, targettedBlockLabel);
        const positionChanges = layoutedElements.nodes.map(
          (node): NodeChange<AppNode> => ({
            type: "position",
            id: node.id,
            position: node.position,
          }),
        );
        if (readOnly) {
          onNodesChange(positionChanges);
          return layoutedElements;
        }
        // Hold an internal update past the position commit so history records it as drift, not an undo step.
        // The count is global, so read-only canvases must not touch it.
        const changesStore = useWorkflowHasChangesStore.getState();
        if (layoutGuardTimerRef.current !== null) {
          window.clearTimeout(layoutGuardTimerRef.current);
          changesStore.endInternalUpdate();
        }
        changesStore.beginInternalUpdate();
        onNodesChange(positionChanges);
        layoutGuardTimerRef.current = window.setTimeout(() => {
          layoutGuardTimerRef.current = null;
          changesStore.endInternalUpdate();
        }, PRESENTATION_LAYOUT_SETTLE_MS);
        return layoutedElements;
      }
      if (refuseMutationDuringYamlCommit()) {
        pendingLayoutRef.current = true;
        return null;
      }
      pendingLayoutRef.current = false;
      const layoutedElements = layout(nodes, edges, targettedBlockLabel);
      setNodes(layoutedElements.nodes);
      setEdges(layoutedElements.edges);
      return layoutedElements;
    },
    [setNodes, setEdges, targettedBlockLabel, onNodesChange, readOnly],
  );

  // Debounced layout for dimension changes to prevent infinite loops (React error #185)
  // when copy-pasting triggers rapid successive dimension changes
  const debouncedLayoutForDimensions = useDebouncedCallback(
    (tempNodes: Array<AppNode>, currentEdges: Array<Edge>) => {
      if (!canLayoutUnderLock()) {
        pendingLayoutRef.current = true;
        return;
      }
      if (isLayoutingRef.current) {
        if (isEmberOnlyLock()) relayoutAfterLayoutingRef.current = true;
        return;
      }
      isLayoutingRef.current = true;
      try {
        // A collapse/expand toggle (loop/conditional header-resized) is the
        // caller of this debounce; Dagre recomputes every node's x from
        // scratch on any width change (workflowEditorUtils' layoutUtil), so
        // a container's width change shifts every node uniformly under a
        // viewport that didn't move. Counter-translate to cancel that
        // shift, using the always-present, never-nested start node's own x
        // as the anchor: the union bounding box's left edge is NOT a valid
        // signal here, since Dagre renormalizes its coordinate space fresh
        // each layout pass and that edge lands near the same value
        // regardless of width changes elsewhere. Skipped while an explicit
        // fit/jump is animating so the two don't fight.
        const startBefore = tempNodes.find((node) => node.type === "start");
        const layoutedElements = doLayout(tempNodes, currentEdges, true);
        if (!layoutedElements) return;
        if (startBefore && !fitViewInProgressRef.current) {
          const startAfter = layoutedElements.nodes.find(
            (node) => node.id === startBefore.id,
          );
          if (startAfter) {
            const corrected = relayoutDriftCorrection({
              viewport: reactFlowInstance.getViewport(),
              xBefore: startBefore.position.x,
              xAfter: startAfter.position.x,
            });
            if (corrected) {
              // Guard like runPaneRecenter/runFitView: debug mode's
              // constrainPan reacts to onMove and would clamp x back to the
              // lock on the animation's first frame without this.
              const duration = paneRefitDuration();
              fitViewInProgressRef.current = true;
              reactFlowInstance.setViewport(corrected, { duration });
              window.setTimeout(() => {
                fitViewInProgressRef.current = false;
              }, duration + 50);
            }
          }
        }
      } finally {
        // Reset the flag after a short delay to allow React to flush updates
        requestAnimationFrame(() => {
          isLayoutingRef.current = false;
          if (!relayoutAfterLayoutingRef.current) return;
          relayoutAfterLayoutingRef.current = false;
          debouncedLayoutForDimensions(
            reactFlowInstance.getNodes() as Array<AppNode>,
            reactFlowInstance.getEdges(),
          );
        });
      }
    },
    50,
    { leading: true, trailing: true, maxWait: 200 },
  );

  const queueDimensionLayout = useCallback(
    (tempNodes: Array<AppNode>, currentEdges: Array<Edge>) => {
      // The measured size is already stored on the node, so a dropped layout
      // never re-triggers; replay it once the lock clears.
      if (!canLayoutUnderLock()) {
        pendingLayoutRef.current = true;
        return;
      }
      debouncedLayoutForDimensions(tempNodes, currentEdges);
    },
    [debouncedLayoutForDimensions],
  );

  useEffect(() => {
    return useWorkflowYamlEditorStore.subscribe((state, previous) => {
      if (
        (state.commitInProgress && !previous.commitInProgress) ||
        (state.emberAcceptance && !previous.emberAcceptance)
      ) {
        if (debouncedLayoutForDimensions.isPending())
          pendingLayoutRef.current = true;
        debouncedLayoutForDimensions.cancel();
      }
    });
  }, [debouncedLayoutForDimensions]);

  useEffect(() => {
    if (hydrationLocked && !emberOnlyLock) return;
    if (nodesInitialized && !hasCompletedInitialLoad.current) {
      if (!doLayout(nodes, edges, true)) return;
      // After Dagre computes positions, wait one frame for the DOM to update
      // with new positions, then fade in the nodes/edges at their final positions.
      const rafId = requestAnimationFrame(() => {
        setLayoutPhase("initial-load");
        // After the fade-in animation completes, enable normal transform transitions
        fadeTimerRef.current = setTimeout(() => {
          setLayoutPhase("ready");
          // Mark complete only at the terminal phase. Setting it earlier would
          // strand layoutPhase at "pre-layout" (stuck logo loader) if this async
          // advance is cancelled by a nodesInitialized re-flip — e.g. the
          // recording flow toggling editor visibility or injecting fresh nodes.
          hasCompletedInitialLoad.current = true;
        }, 350);
      });
      return () => {
        cancelAnimationFrame(rafId);
        if (fadeTimerRef.current) clearTimeout(fadeTimerRef.current);
      };
    }
    // Initial-load layout fires once when nodesInitialized flips true;
    // re-running on every nodes/edges/doLayout change would re-trigger the
    // pre-layout fade after every edit.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [nodesInitialized, hydrationLocked, emberOnlyLock]);

  // Re-layout when the targeted block changes to account for the status row
  // that appears when a block is being debugged
  useEffect(() => {
    // Clear the focus marker when focus is removed (e.g. navigating from
    // /:run/:label/build back to /build) so re-focusing the same label later
    // still triggers the status-row relayout and budget reset.
    if (!targettedBlockLabel) {
      lastLaidOutTargetLabelRef.current = undefined;
      return;
    }
    if (
      nodesInitialized &&
      lastLaidOutTargetLabelRef.current !== targettedBlockLabel
    ) {
      // A new focus is a genuine change, so re-arm the convergence budget that
      // the previous block's status-row resize may have exhausted.
      lastLaidOutTargetLabelRef.current = targettedBlockLabel;
      resetDimensionConvergence(dimensionConvergenceRef.current);
      doLayout(nodes, edges, true);
    }
    // Re-layout only when the targeted (debugged) block label changes.
    // nodes/edges/doLayout intentionally omitted: a normal edit already
    // triggers its own layout pass, and re-running here would fight the
    // user's interactive position changes.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [targettedBlockLabel, nodesInitialized]);

  useEffect(() => {
    if ((hydrationLocked && !emberOnlyLock) || !pendingLayoutRef.current)
      return;
    // Cleared first: the presentation layout's position commit re-runs this effect.
    pendingLayoutRef.current = false;
    // The transaction may have replaced the graph since layout was requested.
    doLayout(nodes, edges, true);
  }, [hydrationLocked, emberOnlyLock, nodes, edges, doLayout]);

  // Re-layout when a loop node's header height changes (e.g., data schema toggled)
  useEffect(() => {
    const timerRef: { current: ReturnType<typeof setTimeout> | null } = {
      current: null,
    };
    const handleLoopHeaderResized = () => {
      collapseRelayoutBeforeDebounceRef.current = true;
      // Delay to let React process the updateNodeData state change
      if (timerRef.current !== null) clearTimeout(timerRef.current);
      timerRef.current = setTimeout(() => {
        timerRef.current = null;
        const currentNodes = reactFlowInstance.getNodes() as Array<AppNode>;
        const currentEdges = reactFlowInstance.getEdges();
        queueDimensionLayout(currentNodes, currentEdges);
        collapseRelayoutBeforeDebounceRef.current = false;
      }, 10);
    };

    window.addEventListener("loop-header-resized", handleLoopHeaderResized);
    return () => {
      window.removeEventListener(
        "loop-header-resized",
        handleLoopHeaderResized,
      );
      if (timerRef.current !== null) clearTimeout(timerRef.current);
    };
  }, [reactFlowInstance, queueDimensionLayout]);

  // Re-layout when a conditional node's header height changes (e.g., expression textarea resized)
  useEffect(() => {
    const timerRef: { current: ReturnType<typeof setTimeout> | null } = {
      current: null,
    };
    const handleConditionalHeaderResized = () => {
      collapseRelayoutBeforeDebounceRef.current = true;
      // Delay to let React process the updateNodeData state change
      if (timerRef.current !== null) clearTimeout(timerRef.current);
      timerRef.current = setTimeout(() => {
        timerRef.current = null;
        const currentNodes = reactFlowInstance.getNodes() as Array<AppNode>;
        const currentEdges = reactFlowInstance.getEdges();
        queueDimensionLayout(currentNodes, currentEdges);
        collapseRelayoutBeforeDebounceRef.current = false;
      }, 10);
    };

    window.addEventListener(
      "conditional-header-resized",
      handleConditionalHeaderResized,
    );
    return () => {
      window.removeEventListener(
        "conditional-header-resized",
        handleConditionalHeaderResized,
      );
      if (timerRef.current !== null) clearTimeout(timerRef.current);
    };
  }, [reactFlowInstance, queueDimensionLayout]);

  // Re-layout when a workflow trigger node's async content changes
  // (e.g., target workflow parameters finish loading, skeleton → actual fields)
  useEffect(() => {
    const timerRef: { current: ReturnType<typeof setTimeout> | null } = {
      current: null,
    };
    const handleTriggerContentChanged = () => {
      if (timerRef.current !== null) clearTimeout(timerRef.current);
      timerRef.current = setTimeout(() => {
        timerRef.current = null;
        const currentNodes = reactFlowInstance.getNodes() as Array<AppNode>;
        const currentEdges = reactFlowInstance.getEdges();
        queueDimensionLayout(currentNodes, currentEdges);
      }, 10);
    };

    window.addEventListener(
      "workflow-trigger-content-changed",
      handleTriggerContentChanged,
    );
    return () => {
      window.removeEventListener(
        "workflow-trigger-content-changed",
        handleTriggerContentChanged,
      );
      if (timerRef.current !== null) clearTimeout(timerRef.current);
    };
  }, [reactFlowInstance, queueDimensionLayout]);

  useEffect(() => {
    const topLevelBlocks = getWorkflowBlocks(nodes, edges);
    const debuggable = topLevelBlocks.filter((block) =>
      debuggableWorkflowBlockTypes.has(block.block_type),
    );

    for (const node of nodes) {
      const childBlocks = getOrderedChildrenBlocks(nodes, edges, node.id);

      for (const child of childBlocks) {
        if (debuggableWorkflowBlockTypes.has(child.block_type)) {
          debuggable.push(child);
        }
      }
    }

    onDebuggableBlockCountChange?.(debuggable.length);
  }, [nodes, edges, onDebuggableBlockCountChange]);

  const constructSaveData = useCallback((): WorkflowSaveData => {
    const blocks = keepUneditedBlockFields(
      getWorkflowBlocks(nodes, edges),
      workflow,
    );
    const { blocks: upgradedBlocks, version: workflowDefinitionVersion } =
      upgradeWorkflowDefinitionToVersionTwo(
        blocks,
        workflow.workflow_definition.version,
      );
    const settings = getWorkflowSettings(nodes);
    const parametersInYAMLConvertibleJSON = convertToParametersYAML(parameters);
    const echoParameters = convertEchoParameters(parameterBaseline);

    return {
      parameters: [...echoParameters, ...parametersInYAMLConvertibleJSON],
      blocks: upgradedBlocks,
      workflowDefinitionVersion,
      title,
      description,
      settings,
      workflow,
    };
  }, [
    nodes,
    edges,
    parameters,
    parameterBaseline,
    title,
    description,
    workflow,
  ]);

  // Studio unsaved-changes baseline: freeze a clean snapshot at the
  // first user interaction after a load/save, so post-load canvas
  // materialization (e.g. a login-block credential autofill, which flips
  // hasChanges without a user gesture) is absorbed into the baseline instead of
  // reading as a user edit. Clear it when the workflow returns to clean, and
  // keep the dot's contentDirty flag in sync with the draft. Studio-only.
  const hasChangesFlag = workflowChangesStore.hasChanges;
  useEffect(() => {
    if (!embedded || readOnly || hasChangesFlag) {
      return;
    }
    useWorkflowSnapshotStore.getState().clearSnapshot();
  }, [embedded, readOnly, hasChangesFlag]);

  // Timestamp of the last discrete user gesture. The dirtiness effect below uses
  // it to tell a user edit (change lands within a gesture window) from post-load
  // materialization (a change with no preceding gesture), so autofill after an
  // early interaction is absorbed into the baseline rather than shown as an edit.
  const lastUserGestureAtRef = useRef(0);
  // A held pointer means a drag may be in progress: the graph re-serializes per
  // frame but its content can't change until the drop, so the dirtiness effect
  // skips the per-frame diff while this is set (it settles at pointerup).
  const pointerDownRef = useRef(false);
  useEffect(() => {
    if (!embedded || readOnly) {
      return;
    }
    const captureBaseline = () => {
      if (useWorkflowSnapshotStore.getState().snapshot === null) {
        useWorkflowSnapshotStore.getState().captureSnapshot();
      }
    };
    const markGesture = () => {
      lastUserGestureAtRef.current = Date.now();
    };
    const onPointerDown = () => {
      pointerDownRef.current = true;
      markGesture();
      captureBaseline();
    };
    const onPointerUp = () => {
      pointerDownRef.current = false;
      markGesture();
    };
    const onKeyDown = (event: KeyboardEvent) => {
      if (showDoc && event.key === "Escape") return;
      markGesture();
      captureBaseline();
    };
    document.addEventListener("pointerdown", onPointerDown, true);
    document.addEventListener("pointerup", onPointerUp, true);
    document.addEventListener("pointercancel", onPointerUp, true);
    document.addEventListener("keydown", onKeyDown, true);
    const unsubscribeBufferedEdits = subscribeToBufferedEdits(markGesture);
    return () => {
      document.removeEventListener("pointerdown", onPointerDown, true);
      document.removeEventListener("pointerup", onPointerUp, true);
      document.removeEventListener("pointercancel", onPointerUp, true);
      document.removeEventListener("keydown", onKeyDown, true);
      unsubscribeBufferedEdits();
    };
  }, [embedded, readOnly, showDoc]);

  // Must run before the dirtiness effect below, which reads getSaveData: on a
  // remount (e.g. leaving Version history) it would otherwise diff the old draft.
  useEffect(() => {
    if (readOnly) {
      // Comparison canvases mount FlowRenderer twice and must not stomp the
      // editor's getSaveData callback that header-level save/navigation-save
      // actions read from.
      return;
    }
    setGetSaveDataRef.current(constructSaveData);
  }, [constructSaveData, readOnly]);

  // Debounced for user edits: constructSaveData changes per-frame during a node
  // drag, and recomputing dirtiness serializes the whole graph — coalesce to
  // once the draft settles (the dot updating a moment late is imperceptible).
  const scheduleUserDirtyRefresh = useDebouncedCallback(() => {
    useWorkflowSnapshotStore.getState().noteDraftChange(true);
  }, 200);
  useEffect(() => {
    if (!embedded || readOnly) {
      return;
    }
    const userDriven =
      Date.now() - lastUserGestureAtRef.current <= USER_EDIT_GESTURE_WINDOW_MS;
    if (userDriven) {
      scheduleUserDirtyRefresh();
    } else if (!pointerDownRef.current) {
      // Post-load materialization (e.g. login autofill) is a one-off — resolve
      // it promptly so the baseline absorbs it before the dot or the summary can
      // flash a phantom edit. Skipped while a pointer is held so a long node
      // drag doesn't re-serialize the whole graph every frame; a drag settles at
      // pointerup, where the drop's constructSaveData change re-runs this.
      useWorkflowSnapshotStore.getState().noteDraftChange(false);
    }
  }, [embedded, readOnly, constructSaveData, scheduleUserDirtyRefresh]);
  // A Code-editor edit changes only the YAML draft, so constructSaveData is
  // unchanged and the effect above never fires for it. The editor's keystrokes
  // also don't reach the canvas gesture window that effect classifies on, and
  // the draft only ever changes via user typing — so refresh as a user edit
  // directly. Routing through that classification would read the edit as
  // materialization and absorb it into the baseline, leaving the dot dark.
  useEffect(() => {
    if (!embedded || readOnly) {
      return;
    }
    return subscribeToYamlDraftChanges(scheduleUserDirtyRefresh);
  }, [embedded, readOnly, scheduleUserDirtyRefresh]);

  const hasBlockNode = nodes.some(isWorkflowBlockNode);
  const hasComputerUseNode = nodes.some(isComputerUseNode);
  useEffect(() => {
    if (readOnly) {
      return;
    }
    useWorkflowHasChangesStore.setState({
      editorHasBlocks: hasBlockNode,
      editorHasComputerUseBlock: hasComputerUseNode,
    });
  }, [hasBlockNode, hasComputerUseNode, readOnly]);
  useEffect(() => {
    if (readOnly) {
      return;
    }
    return () =>
      useWorkflowHasChangesStore.setState({
        editorHasBlocks: null,
        editorHasComputerUseBlock: null,
      });
  }, [readOnly]);

  async function handleSave(): Promise<boolean> {
    if (integrationUpdatesEnabled) useRequiredAttemptStore.getState().attempt();
    // With the YAML editor open (e.g. the nav-blocker "Save changes" dialog),
    // persist the parsed draft directly instead of the stale pre-edit canvas.
    if (useWorkflowYamlEditorStore.getState().active) {
      return commitYamlDraft(true);
    }
    useWorkflowYamlEditorStore.getState().flushDraft?.();
    flushBufferedEditorEdits();
    const currentNodes = reactFlowInstance.getNodes() as Array<AppNode>;
    const errors = getWorkflowErrors(
      currentNodes,
      activeOrgId,
      integrationUpdatesEnabled,
    );
    if (errors.length > 0) {
      toast({
        title: "Can not save workflow because of errors:",
        description: (
          <div className="space-y-2">
            {errors.map((error) => (
              <p key={error}>{error}</p>
            ))}
          </div>
        ),
        variant: "destructive",
      });
      return false;
    }
    try {
      await saveWorkflow.mutateAsync(undefined);
      return true;
    } catch {
      return false;
    }
  }

  const deleteNode = useCallback(
    (id: string) => {
      const node = nodes.find((node) => node.id === id);
      if (!node || !isWorkflowBlockNode(node)) {
        return;
      }
      const nodesToDelete = descendants(nodes, id);
      const deletedNodeLabel = node.data.label;
      const newNodes = nodes.filter(
        (node) => !nodesToDelete.includes(node) && node.id !== id,
      );
      const newEdges = edges.flatMap((edge) => {
        if (edge.source === id) {
          return [];
        }
        if (
          nodesToDelete.some(
            (node) => node.id === edge.source || node.id === edge.target,
          )
        ) {
          return [];
        }
        if (edge.target === id) {
          const nextEdge = edges.find((edge) => edge.source === id);
          if (nextEdge) {
            // connect the old incoming edge to the next node if both of them exist
            // also take the type of the old edge for plus button edge vs default
            return [
              {
                ...edge,
                type: nextEdge.type,
                target: nextEdge.target,
              },
            ];
          }
          return [edge];
        }
        return [edge];
      });

      if (newNodes.every((node) => node.type === "nodeAdder")) {
        // No user created nodes left, so return to the empty state.
        doLayout([], []);
        return;
      }

      const target = blockDeleteTarget(
        nodes,
        id,
        new Set(parameters.map((parameter) => parameter.key)),
      );
      const newNodesWithUpdatedParameters = target.parameterKeys.reduce(
        (updated, key) =>
          removeKeyFromNodesParameterKeys(updated, key, deletedNodeLabel),
        removeJinjaReferenceFromNodes(newNodes, target.jinjaKeys),
      );

      workflowChangesStore.setHasChanges(true);
      postHog.capture("builder.block.removed", {
        org_id: workflow.organization_id,
        workflow_permanent_id: workflow.workflow_permanent_id,
        block_type: blockTypeFromNode(node) ?? node.type,
      });

      // Clear the sidebar selection if the deleted block (or any of its
      // descendants) was the currently-selected one. Without this, the
      // sidebar keeps rendering against a stale id and `getNode` returns
      // undefined, leaving an empty/invalid inspector until the user
      // manually dismisses it.
      const currentSelected = useWorkflowPanelStore.getState().selectedBlockId;
      if (currentSelected !== null && target.deletedIds.has(currentSelected)) {
        useWorkflowPanelStore.getState().setSelectedBlockId(null);
      }

      doLayout(newNodesWithUpdatedParameters, newEdges);
    },
    [
      nodes,
      edges,
      parameters,
      doLayout,
      workflowChangesStore,
      postHog,
      workflow.organization_id,
      workflow.workflow_permanent_id,
    ],
  );

  // Use a ref to always have access to the latest deleteNode without causing re-renders
  const deleteNodeRef = useRef(deleteNode);
  useEffect(() => {
    deleteNodeRef.current = deleteNode;
  }, [deleteNode]);

  // Callback for requesting node deletion (opens confirmation dialog in parent)
  // Uses ref to avoid recreating on every nodes/edges change while still using latest deleteNode
  const requestDeleteNode = useCallback(
    (id: string, label: string) => {
      // Read-only canvases (WorkflowComparisonPanel) mount FlowRenderer
      // without `onRequestDeleteNode`. Without this gate the fallback
      // would mutate the graph and flip `hasChanges` while the user is
      // only reviewing versions.
      if (readOnly) return;
      if (onRequestDeleteNode) {
        onRequestDeleteNode(id, label, () => deleteNodeRef.current(id));
      } else {
        // Fallback: delete directly if no confirmation handler provided
        deleteNodeRef.current(id);
      }
    },
    [onRequestDeleteNode, readOnly],
  );

  const duplicateNode = useCallback(
    (id: string) => {
      const result = duplicateBlockBelow({
        nodes,
        edges,
        nodeId: id,
        generateId: nanoid,
        generateLabel: (labels) =>
          generateNodeLabel(
            labels,
            parameters.map((parameter) => parameter.key),
          ),
        dropLegacyEngines: legacyEnginesDisabled,
      });

      if (!result) {
        return;
      }

      workflowChangesStore.setHasChanges(true);
      postHog.capture("builder.block.duplicated", {
        org_id: workflow.organization_id,
        workflow_permanent_id: workflow.workflow_permanent_id,
        position: result.position,
        source_block_id: id,
      });
      doLayout(result.nodes, result.edges);
      useWorkflowPanelStore
        .getState()
        .setSelectedBlockId(result.duplicatedNodeId);
    },
    [
      nodes,
      edges,
      parameters,
      legacyEnginesDisabled,
      doLayout,
      workflowChangesStore,
      postHog,
      workflow.organization_id,
      workflow.workflow_permanent_id,
    ],
  );

  const duplicateNodeCallback = useCallback(
    (id: string) => setTimeout(() => duplicateNode(id), 0),
    [duplicateNode],
  );

  function transmuteNode(id: string, nodeType: string) {
    const nodeToTransmute = nodes.find((node) => node.id === id);

    if (!nodeToTransmute || !isWorkflowBlockNode(nodeToTransmute)) {
      return;
    }

    const newNode = createNode(
      { id: nodeToTransmute.id, parentId: nodeToTransmute.parentId },
      nodeType as NonNullable<WorkflowBlockNode["type"]>,
      nodeToTransmute.data.label,
    );

    const newNodes = nodes.map((node) => {
      if (node.id === id) {
        return newNode;
      }
      return node;
    });

    workflowChangesStore.setHasChanges(true);
    doLayout(newNodes, edges);
  }

  const editorElementRef = useRef<HTMLDivElement>(null);

  // A collapse/accordion animation settles the node at a new height; the layout
  // budget can drop its final relayout, so force one (delegated via animationend).
  useEffect(() => {
    const root = editorElementRef.current;
    if (!root) {
      return;
    }
    let relayoutFrame: number | null = null;
    const handleAnimationEnd = (event: AnimationEvent) => {
      if (!isHeightCollapseAnimation(event.animationName)) {
        return;
      }
      // Defer two frames so React Flow commits the post-animation measurement
      // (Radix resolves the height back to `auto`) before we read it.
      if (relayoutFrame !== null) {
        cancelAnimationFrame(relayoutFrame);
      }
      relayoutFrame = requestAnimationFrame(() => {
        relayoutFrame = requestAnimationFrame(() => {
          relayoutFrame = null;
          const currentNodes = reactFlowInstance.getNodes() as Array<AppNode>;
          const currentEdges = reactFlowInstance.getEdges();
          queueDimensionLayout(currentNodes, currentEdges);
        });
      });
    };
    root.addEventListener("animationend", handleAnimationEnd);
    return () => {
      root.removeEventListener("animationend", handleAnimationEnd);
      if (relayoutFrame !== null) {
        cancelAnimationFrame(relayoutFrame);
      }
    };
  }, [reactFlowInstance, queueDimensionLayout]);

  // Ordered ids of the top-level sortable siblings. M2 extends this with a
  // scope per loop container and per conditional branch
  // so a drag inside a nested container only reorders that
  // container's siblings.
  const topLevelSortableIds = useMemo(
    () => getOrderedBlockIdsAtScope({ nodes, edges, scope: TOP_LEVEL_SCOPE }),
    [nodes, edges],
  );

  // One scope per loop container. Each loop scope resolves its own
  // parentId-owned `__start_block__` head and `NodeAdderNode` tail, so its
  // ordered sibling ids exclude the head/tail and list only the loop's
  // direct children. Nested loops each get their own entry.
  const loopScopes: Array<{
    scope: SortableBlockScopeDescriptor;
    items: Array<string>;
  }> = useMemo(() => {
    return collectLoopScopes(nodes).map((scope) => ({
      scope,
      items: getOrderedBlockIdsAtScope({ nodes, edges, scope }),
    }));
  }, [nodes, edges]);

  // One scope per (conditionalNode, branch). A conditional shares a single
  // START and a single NodeAdder across all its branches, but each branch's
  // chain is fanned out via branch-tagged edges. Mounting one
  // SortableContext per branch keeps drops confined: branch A's sortable ids
  // are the branch A sibling chain, so a drag that originates in branch A
  // will only match an over id from branch A during hit testing.
  const conditionalBranchScopes: Array<{
    scope: SortableBlockScopeDescriptor;
    items: Array<string>;
  }> = useMemo(() => {
    return collectConditionalBranchScopes(nodes, edges).map((scope) => ({
      scope,
      items: getOrderedBlockIdsAtScope({ nodes, edges, scope }),
    }));
  }, [nodes, edges]);

  // Pre-computed `scopeKey → ordered ids` so onDndDragOver can derive the
  // drop indicator from cached order without re-walking the edge list on
  // every pointer event during a drag.
  const orderedIdsByScopeKey = useMemo(() => {
    const map = new Map<string, Array<string>>();
    map.set(getScopeKey(TOP_LEVEL_SCOPE), topLevelSortableIds);
    for (const { scope, items } of loopScopes) {
      map.set(getScopeKey(scope), items);
    }
    for (const { scope, items } of conditionalBranchScopes) {
      map.set(getScopeKey(scope), items);
    }
    return map;
  }, [topLevelSortableIds, loopScopes, conditionalBranchScopes]);

  // Resolve the scope that owns a given node id. A node whose parent is a
  // loop belongs to that loop's scope; a node whose parent is a conditional
  // belongs to its branch-specific scope (read from the node's
  // data.conditionalBranchId). Everything else falls through to
  // TOP_LEVEL_SCOPE.
  const scopeForActiveId = useCallback(
    (activeId: string): SortableBlockScopeDescriptor => {
      const activeNode = nodes.find((node) => node.id === activeId);
      const parentId = activeNode?.parentId ?? null;
      if (parentId === null) return TOP_LEVEL_SCOPE;
      const parentNode = nodes.find((node) => node.id === parentId);
      if (parentNode?.type === "loop") {
        return { parentId, conditionalBranchId: null };
      }
      if (parentNode?.type === "conditional") {
        // A conditional child without a branch id is a malformed node (it
        // would not be visible under any branch). Fall back to the top-level
        // scope so the drop is rejected rather than routed to an arbitrary
        // branch.
        if (
          activeNode &&
          isWorkflowBlockNode(activeNode) &&
          activeNode.data.conditionalBranchId
        ) {
          return {
            parentId,
            conditionalBranchId: activeNode.data.conditionalBranchId,
          };
        }
        return TOP_LEVEL_SCOPE;
      }
      return TOP_LEVEL_SCOPE;
    },
    [nodes],
  );

  // Scope-aware collision detection. The nested `SortableBlockScope`
  // mounts are siblings, not ancestors, of the per-node `useSortable`
  // calls in `withSortableBlock`, so dnd-kit binds every draggable to
  // the nearest ancestor `SortableContext` — the top-level scope.
  // Without filtering, `closestCenter` would report a top-level sibling
  // as the `over` candidate even when the user is dragging a loop /
  // branch child, and `classifyBlockDrop` would reject the drop as
  // cross-scope. Filter `droppableContainers` to the active block's
  // scope first so `closestCenter` only considers in-scope siblings.
  const collisionDetection = useCallback(
    (args: Parameters<typeof closestCenter>[0]) => {
      const activeId = String(args.active.id);
      const activeScopeKey = getScopeKey(scopeForActiveId(activeId));
      const filtered = args.droppableContainers.filter((container) => {
        return (
          getScopeKey(scopeForActiveId(String(container.id))) === activeScopeKey
        );
      });
      return closestCenter({ ...args, droppableContainers: filtered });
    },
    [scopeForActiveId],
  );

  // Pointer + keyboard sensors live together in `useDragSensors` so the
  // DndContext accepts both mouse/touch drags (5 px activation threshold
  // keeps clicks on the grip handle from immediately initiating a drag)
  // and keyboard-driven reorders routed through `sortableKeyboardCoordinates`.
  // The keyboard getter is wrapped with scope-aware filtering so arrow-key
  // reorders inside a loop/conditional only consider in-scope siblings,
  // matching the pointer-path `collisionDetection` above. The getter reads
  // through a ref so the underlying scope resolver can change with `nodes`
  // without forcing dnd-kit to re-instantiate sensors mid-drag.
  const scopeForActiveIdRef = useRef(scopeForActiveId);
  scopeForActiveIdRef.current = scopeForActiveId;
  const scopeAwareKeyboardCoordinates = useMemo(
    () =>
      createScopeAwareKeyboardCoordinates((id: string) =>
        getScopeKey(scopeForActiveIdRef.current(id)),
      ),
    [],
  );
  const dndSensors = useDragSensors(scopeAwareKeyboardCoordinates);

  // Replace dnd-kit's default id-based announcements with label-driven
  // messages so VoiceOver / NVDA users hear which block they picked up /
  // moved / dropped. Memoised on `nodes` so DndContext receives the same
  // object reference between renders that don't change the label set; the
  // dependency on `nodes` still guarantees the post-reorder labels are
  // visible by the time onDragEnd fires.
  const dndAnnouncements = useMemo(
    () => buildDragAnnouncements(nodes),
    [nodes],
  );

  // Commit a reorder drop in a single atomic mutation so the chain never
  // renders in an intermediate invalid state. Mirrors the rewire pattern
  // from deleteNode: drop the block out of its old slot and splice it into
  // the destination slot, then hand the new edges to doLayout alongside the
  // untouched nodes. The scope is resolved from the active block's parentId
  // so a drag inside a loop only touches that loop's sibling chain.
  //
  // Every refusal path routes through `showDropBlockedToast` so
  // users see a consistent, accessible message that names the specific
  // constraint — forward-reference, finally-pin, cross-scope, or a debug/
  // recording mode gate — instead of a silent no-op.
  // Track the currently-dragging node id so the DragOverlay can
  // render a label ghost following the pointer. Cleared at the start of
  // every outcome path in `onDndDragEnd` and on `onDragCancel` so the ghost
  // never outlives the gesture (including refused drops).
  const [activeDragId, setActiveDragId] = useState<string | null>(null);
  // Insertion-line indicator state. Derived per drag-over event
  // from the active + over ids via `deriveDropIndicator` and rendered by
  // `<DropPositionIndicator />` as a sibling of `<ReactFlow>`. Cross-scope
  // hovers return null from the helper, which matches the existing
  // classifier's cross-scope refusal.
  const [dropIndicator, setDropIndicator] = useState<DropIndicatorState>(null);
  // Mirror the local active drag id to a shared store so useWorkflowHistory
  // (mounted in Workspace, outside the FlowRenderer subtree) can gate
  // undo/redo on dnd-kit drag activity, not just RF node.dragging.
  const setSharedDndActiveDragId = useDndDragActivityStore(
    (s) => s.setActiveDragId,
  );
  const onDndDragStart = useCallback(
    (event: DragStartEvent) => {
      const id = String(event.active.id);
      setActiveDragId(id);
      setSharedDndActiveDragId(id);
    },
    [setSharedDndActiveDragId],
  );
  const onDndDragCancel = useCallback(() => {
    setActiveDragId(null);
    setSharedDndActiveDragId(null);
    setDropIndicator(null);
  }, [setSharedDndActiveDragId]);
  // If the editor unmounts mid-drag (route change, view swap), dnd-kit's
  // end/cancel handlers may never fire and the shared activity flag would
  // stay set, permanently disabling undo/redo via isDndDragInFlight().
  useEffect(() => {
    return () => {
      setSharedDndActiveDragId(null);
    };
  }, [setSharedDndActiveDragId]);
  const onDndDragOver = useCallback(
    (event: DragOverEvent) => {
      const { active, over } = event;
      if (!over) {
        setDropIndicator(null);
        return;
      }
      const activeId = String(active.id);
      const overId = String(over.id);
      const scope = scopeForActiveId(activeId);
      const order = orderedIdsByScopeKey.get(getScopeKey(scope)) ?? [];
      setDropIndicator(deriveDropIndicator({ order, activeId, overId }));
    },
    [orderedIdsByScopeKey, scopeForActiveId],
  );

  const onDndDragEnd = useCallback(
    (event: DragEndEvent) => {
      setActiveDragId(null);
      setSharedDndActiveDragId(null);
      setDropIndicator(null);
      // Read-only canvases (WorkflowComparisonPanel) must not commit
      // reorders, capture history, or mark the workflow dirty even if a
      // drag somehow reaches here (keyboard/programmatic).
      if (readOnly) return;
      const { active, over } = event;
      if (!over) return;
      const activeId = String(active.id);
      const overId = String(over.id);
      if (activeId === overId) return;

      const activeNode = nodes.find((node) => node.id === activeId);
      // Fall back to the node id so the toast still has a recognizable
      // token when a label is missing — shouldn't happen in practice
      // because labels are required, but better than an empty quoted
      // string in the description.
      const movedBlockLabel =
        typeof activeNode?.data?.label === "string" &&
        activeNode.data.label.length > 0
          ? activeNode.data.label
          : activeId;

      // Drag-mode gate: grip handle is already disabled at the DOM level when
      // the canvas is locked, but keyboard/programmatic drags reach here.
      const dragModeGateInputs: DragModeGateInputs = {
        isCanvasLocked,
      };
      if (isDragGatedByMode(dragModeGateInputs)) {
        showDropBlockedToast({ kind: "drag-mode" });
        return;
      }

      const scope = scopeForActiveId(activeId);
      // Resolve the finally-block node id (if configured) so the rewire
      // helper can refuse drops that would displace it from the tail of
      // the top-level chain — extending the same !parentId gate used by
      // NodeAdderNode to disable appending past the finally block
      const finallyBlockId = findFinallyBlockNodeId(nodes, finallyBlockLabel);
      const outcome = classifyBlockDrop({
        nodes,
        edges,
        scope,
        activeId,
        overId,
        finallyBlockId,
      });
      if (outcome.kind === "noop") return;
      if (outcome.kind === "blocked") {
        if (outcome.reason === "finally-pin") {
          showDropBlockedToast({
            kind: "finally-pin",
            // `finallyBlockLabel` is non-null here because the classifier
            // only returns `finally-pin` when the caller supplied a
            // matching node id — which requires the label to be set.
            finallyBlockLabel: finallyBlockLabel ?? "",
          });
        } else if (outcome.reason === "chain-mismatch") {
          showDropBlockedToast({ kind: "chain-mismatch" });
        } else {
          showDropBlockedToast({
            kind: "cross-scope",
            movedBlockLabel,
          });
        }
        return;
      }

      // Block drops that would create a forward reference (a block that
      // contains {{movedBlock}} and now precedes the moved block). Skyvern
      // evaluates blocks in chain order, so unresolved forward refs would
      // silently null out at execution time.
      const violations = findForwardReferenceViolations({
        nodes,
        newOrder: outcome.newOrder,
        movedNodeId: activeId,
      });
      if (violations.length > 0) {
        showDropBlockedToast({
          kind: "forward-reference",
          movedBlockLabel,
          referrerLabels: violations.map((v) => v.referrerLabel),
        });
        return;
      }

      // Ask the history hook to treat the upcoming atomic mutation as a
      // single user-edit entry. Called BEFORE doLayout so the
      // post-commit capture effect sees the flag already set and the
      // rewire-plus-layout lands as one undo step instead of a debounced
      // tail that could either merge with a later edit or never fire if
      // the user promptly navigates away.
      captureHistoryImmediately?.();
      doLayout(nodes, outcome.edges);
      workflowChangesStore.setHasChanges(true);
    },
    [
      nodes,
      edges,
      doLayout,
      workflowChangesStore,
      scopeForActiveId,
      finallyBlockLabel,
      isCanvasLocked,
      captureHistoryImmediately,
      readOnly,
      setSharedDndActiveDragId,
    ],
  );

  useAutoPan(editorElementRef, nodes);
  useAutoGenerateWorkflowTitle(nodes, edges, readOnly);
  useResolveDefaultGoogleSheetsCredential(
    nodes,
    readOnly,
    workflow.workflow_permanent_id ?? null,
  );

  useEffect(() => {
    doLayout(nodes, edges, true);
    // Trigger re-layout only when the parent container resizes. nodes/edges
    // mutations have their own layout paths and including them here would
    // double-layout after every edit.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [containerResizeTrigger]);

  // Re-layout after every undo/redo. The history hook strips runtime
  // `measured`/`width`/`height` from snapshots so React Flow re-measures
  // after restore — but the dimension-change re-layout path can race the
  // new render (notably when undoing across a loop/conditional expand
  // toggle), leaving children at coordinates from the prior container
  // layout. Wait one frame for the restored nodes to commit + measure,
  // then re-run Dagre against the fresh sizes.
  useEffect(() => {
    if (!historyApplyTrigger) return;
    const rafId = requestAnimationFrame(() => {
      const currentNodes = reactFlowInstance.getNodes() as Array<AppNode>;
      const currentEdges = reactFlowInstance.getEdges();
      doLayout(currentNodes, currentEdges, true);
    });
    return () => cancelAnimationFrame(rafId);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [historyApplyTrigger]);

  // Studio pane fit. The editor pane can mount hidden (display:none while
  // closed) and resizes in discrete steps as sibling panes toggle. Fit once
  // when the initial Dagre pass has settled AND the pane is visible; after
  // that, a pane-layout change recenters once the flex layout
  // settles, and a debounced ResizeObserver re-fits only when a real
  // geometry change leaves the viewport stranded, so neither path fights a
  // deliberate pan/zoom.
  const hasInitialPaneFitRef = useRef(false);
  const initialPaneInteractionAtRef = useRef(0);
  const lastPaneSizeRef = useRef<{ width: number; height: number } | null>(
    null,
  );
  const pendingPaneRecenterRef = useRef(false);
  const paneLayoutChangedAtRef = useRef(0);
  const paneSettleTimerRef = useRef<number | null>(null);
  const paneSettleRef = useRef<(() => void) | null>(null);
  const initialPaneTargetRef = useRef<{
    nodeId: string;
    // No block was chosen: zoom out only as far as the flow's width needs.
    fitWidth: boolean;
    ready: boolean;
    interactionAt: number;
  } | null>(null);
  const layoutSettledRef = useRef(false);
  layoutSettledRef.current = layoutPhase === "ready" && nodesInitialized;

  // One debounce shared by the ResizeObserver and pane-layout changes, so a
  // recenter fires once, after the last of the layout event and its resize
  // burst (per-frame reactions exhaust the dimension→layout budget).
  const schedulePaneSettle = useCallback(() => {
    if (paneSettleTimerRef.current !== null) {
      window.clearTimeout(paneSettleTimerRef.current);
    }
    paneSettleTimerRef.current = window.setTimeout(() => {
      paneSettleTimerRef.current = null;
      paneSettleRef.current?.();
    }, PANE_FIT_DEBOUNCE_MS);
  }, []);

  const centerEntryTarget = useCallback(
    (pane: { width: number; height: number }) => {
      const target = initialPaneTargetRef.current;
      if (!target?.ready) return false;
      const node = reactFlowInstance.getNode(target.nodeId);
      const internal = reactFlowInstance.getInternalNode(target.nodeId);
      if (!node || node.hidden || !internal) return false;
      const nodeBounds = {
        ...internal.internals.positionAbsolute,
        width: internal.measured.width ?? 0,
        height: internal.measured.height ?? 0,
      };
      const viewport = target.fitWidth
        ? entryWidthFitViewport({
            pane,
            bounds: reactFlowInstance.getNodesBounds(
              reactFlowInstance.getNodes().filter((n) => !n.hidden),
            ),
            start: nodeBounds,
          })
        : centeredNodeViewport({ pane, bounds: nodeBounds });
      if (!viewport) return false;
      fitViewInProgressRef.current = true;
      void reactFlowInstance.setViewport(viewport);
      window.setTimeout(() => {
        fitViewInProgressRef.current = false;
      }, 50);
      return true;
    },
    [reactFlowInstance],
  );

  const runPaneRecenter = useCallback(
    (pane: { width: number; height: number }) => {
      const visibleNodes = reactFlowInstance
        .getNodes()
        .filter((node) => !node.hidden);
      if (visibleNodes.length === 0) {
        return;
      }
      const viewport = paneRecenterViewport({
        pane,
        bounds: getNodesBounds(visibleNodes),
        viewport: reactFlowInstance.getViewport(),
      });
      if (viewport === null) {
        return;
      }
      const duration = paneRefitDuration();
      fitViewInProgressRef.current = true;
      reactFlowInstance.setViewport(viewport, { duration });
      window.setTimeout(() => {
        fitViewInProgressRef.current = false;
      }, duration + 50);
    },
    [reactFlowInstance],
  );

  const blockSearchFitTimerRef = useRef<number | null>(null);
  const blockSearchBranchGuardTimerRef = useRef<number | null>(null);
  useEffect(() => {
    return () => {
      if (blockSearchFitTimerRef.current !== null) {
        window.clearTimeout(blockSearchFitTimerRef.current);
        blockSearchFitTimerRef.current = null;
      }
      // Mirrors BranchesEditor's unmount cleanup: a leaked begin without its
      // delayed end would suppress dirty-detection for the whole session.
      if (blockSearchBranchGuardTimerRef.current !== null) {
        window.clearTimeout(blockSearchBranchGuardTimerRef.current);
        blockSearchBranchGuardTimerRef.current = null;
        useWorkflowHasChangesStore.getState().endInternalUpdate();
      }
    };
  }, []);

  // Each focus/locate bumps this; a run superseded by a later one turns its
  // pan + selection into no-ops (and resolves false) so a rapid second Locate
  // wins the viewport instead of racing the first, slower nested reveal.
  const focusGenerationRef = useRef(0);
  const focusBlockForSearch = useCallback(
    (
      nodeId: string,
      entryIsCurrent?: () => boolean,
      framing: FocusFraming = "top-anchored",
    ) => {
      const isCurrent = beginFocusGeneration(focusGenerationRef);
      const canFocus = () =>
        isCurrent() && (!entryIsCurrent || entryIsCurrent());
      const duration = blockJumpDuration();
      if (!entryIsCurrent) {
        lastCanvasInteractionAtRef.current = Date.now();
      }
      const getNodes = () =>
        !canFocus() ? [] : (reactFlowInstance.getNodes() as Array<AppNode>);
      return focusBlockTarget(nodeId, {
        getNodes,
        getInternalNode: (id) => reactFlowInstance.getInternalNode(id),
        getPaneWidth: () =>
          editorElementRef.current?.getBoundingClientRect().width ?? 0,
        getPaneHeight: () =>
          editorElementRef.current?.getBoundingClientRect().height ?? 0,
        // Read at landing time, not at click time: the header may be mid
        // collapse/expand transition, and it slides fully off the pane.
        // Queried from the document because Workspace renders the header as a
        // sibling of this canvas, not a descendant of it.
        getPaneTopInset: () => {
          const pane = editorElementRef.current?.getBoundingClientRect();
          const header = document
            .querySelector("[data-workflow-editor-header]")
            ?.getBoundingClientRect();
          if (!pane || !header) {
            return 0;
          }
          return Math.max(0, header.bottom - pane.top);
        },
        framing,
        viewportZoom: reactFlowInstance.getViewport().zoom,
        duration,
        setViewport: (viewport, options) => {
          // Entry reuses reveal/settle, then centers once at fixed zoom.
          if (entryIsCurrent || !canFocus()) return;
          // An explicit jump outranks any pending pane-layout recenter and,
          // like runFitView, must not be clamped by constrainPan mid-flight.
          lastCanvasInteractionAtRef.current = Date.now();
          fitViewInProgressRef.current = true;
          void reactFlowInstance.setViewport(viewport, options);
          if (blockSearchFitTimerRef.current !== null) {
            window.clearTimeout(blockSearchFitTimerRef.current);
          }
          blockSearchFitTimerRef.current = window.setTimeout(() => {
            blockSearchFitTimerRef.current = null;
            fitViewInProgressRef.current = false;
          }, options.duration + 50);
        },
        selectBlock: (id) => {
          if (!entryIsCurrent && canFocus()) {
            setSelectedBlockId(id);
          }
        },
        // Guarded like expandBlock: a superseded run must not arm the relayout
        // gate, since its expandBlock no-op never fires the header-resize that
        // disarms it, and waitForNodeSettle would time out on every later jump.
        beforeExpand: (label) => {
          if (!canFocus()) return;
          const workflowId = workflow.workflow_permanent_id ?? "__global__";
          if (
            isBlockCollapsedAt(
              useNodeCollapseStore.getState().collapsed,
              workflowId,
              label,
            )
          ) {
            collapseRelayoutBeforeDebounceRef.current = true;
          }
        },
        expandBlock: (label) => {
          if (!canFocus()) return;
          useNodeCollapseStore
            .getState()
            .expandBlock(workflow.workflow_permanent_id ?? "__global__", label);
        },
        switchBranch: (conditionalId, branchId) => {
          if (!canFocus()) return;
          // Same write and dirty-state guard as the branch tab click
          // (BranchesEditor.handleSelectBranch): switching branches is UI
          // state, so the `replace` change must not mark the workflow dirty.
          const changesStore = useWorkflowHasChangesStore.getState();
          if (blockSearchBranchGuardTimerRef.current !== null) {
            window.clearTimeout(blockSearchBranchGuardTimerRef.current);
            changesStore.endInternalUpdate();
          }
          changesStore.beginInternalUpdate();
          reactFlowInstance.updateNodeData(conditionalId, {
            activeBranchId: branchId,
          });
          blockSearchBranchGuardTimerRef.current = window.setTimeout(() => {
            blockSearchBranchGuardTimerRef.current = null;
            changesStore.endInternalUpdate();
          }, 50);
        },
        waitForSettle: (settleNodeId) =>
          waitForNodeSettle(settleNodeId, {
            getNodes,
            getInternalNode: (id) => reactFlowInstance.getInternalNode(id),
            isRelayoutPending: () =>
              collapseRelayoutBeforeDebounceRef.current ||
              isLayoutingRef.current ||
              debouncedLayoutForDimensions.isPending(),
          }),
      }).then((revealed) => revealed && canFocus());
    },
    [
      reactFlowInstance,
      setSelectedBlockId,
      workflow.workflow_permanent_id,
      debouncedLayoutForDimensions,
    ],
  );

  // Registered here (not in shell chrome) because the jump needs this
  // canvas's React Flow instance. Read-only canvases (comparison view)
  // never register, so the pane header's search only drives the live
  // editable canvas.
  useEffect(() => {
    if (!embedded || readOnly) {
      return;
    }
    useWorkflowBlockSearchStore.getState().registerHandle({
      getTargets: () =>
        collectBlockSearchTargets(
          reactFlowInstance.getNodes() as Array<AppNode>,
        ),
      focusBlock: focusBlockForSearch,
    });
    return () => {
      useWorkflowBlockSearchStore.getState().registerHandle(null);
    };
  }, [embedded, readOnly, reactFlowInstance, focusBlockForSearch]);

  // Locate (from the run-blocking panel) reuses the block-search focus engine:
  // a target inside a collapsed loop or an inactive conditional branch is first
  // revealed level by level, then panned into view — a plain fitView would land
  // on empty space. Gated on readOnly only; the engine works on any live canvas
  // (unlike the search-store registration above, which is studio-only).
  // glow(0.85s) x 3 iterations; hold the pulse just past the last cycle.
  const RUN_BLOCKING_LOCATE_PULSE_MS = 2600;
  const locateRequest = useLocateBlockStore((s) => s.request);
  const clearLocate = useLocateBlockStore((s) => s.clearLocate);
  const startLocatePulse = useLocateBlockStore((s) => s.startPulse);
  const clearLocatePulse = useLocateBlockStore((s) => s.clearPulse);
  const locatePulseTimerRef = useRef<number | null>(null);
  const locateMountedRef = useRef(true);
  const locateParentReady =
    !locateRequest?.expectedParentId ||
    nodes.find((node) => node.id === locateRequest.nodeId)?.parentId ===
      locateRequest.expectedParentId;

  useEffect(() => {
    if (readOnly || showDoc || locateRequest === null || !locateParentReady) {
      return;
    }
    const { nodeId } = locateRequest;
    if (!reactFlowInstance.getNode(nodeId)) {
      clearLocate();
      return;
    }
    void focusBlockForSearch(nodeId, undefined, "centered").then((revealed) => {
      // focusBlockForSearch folds in the supersession guard, so a newer Locate
      // resolves this to false: skip the glow and leave the newer request
      // untouched. Clearing here — not in a cleanup that the clear itself would
      // re-fire — is what lets a collapsed/nested reveal finish and still glow.
      // A reveal that resolves after unmount would set the shared pulse and a
      // timer past the cleanup that could have cleared them, glowing a same-id
      // node on the next canvas. Leave the request for that canvas to handle.
      if (revealed === false || !locateMountedRef.current) {
        return;
      }
      startLocatePulse(nodeId);
      if (locatePulseTimerRef.current !== null) {
        window.clearTimeout(locatePulseTimerRef.current);
      }
      locatePulseTimerRef.current = window.setTimeout(() => {
        clearLocatePulse();
        locatePulseTimerRef.current = null;
      }, RUN_BLOCKING_LOCATE_PULSE_MS);
      clearLocate();
    });
  }, [
    locateRequest,
    locateParentReady,
    readOnly,
    showDoc,
    reactFlowInstance,
    focusBlockForSearch,
    clearLocate,
    startLocatePulse,
    clearLocatePulse,
  ]);

  useEffect(() => {
    locateMountedRef.current = true;
    return () => {
      locateMountedRef.current = false;
      invalidateFocusGeneration(focusGenerationRef);
      if (locatePulseTimerRef.current !== null) {
        window.clearTimeout(locatePulseTimerRef.current);
      }
      clearLocatePulse();
    };
  }, [clearLocatePulse]);

  // "initial-load" lands one frame after Dagre positions commit (mid fade-in),
  // so fitting here can't read pre-layout node positions. layoutPhase only
  // advances once nodesInitialized flips, but guard explicitly so a future
  // layout-phase refactor can't reintroduce a zero-size fit.
  useEffect(() => {
    if (!embedded) return;
    hasInitialPaneFitRef.current = false;
    initialPaneInteractionAtRef.current = lastCanvasInteractionAtRef.current;
    initialPaneTargetRef.current = null;
    pendingPaneRecenterRef.current = false;
    lastPaneSizeRef.current = null;
    schedulePaneSettle();
    return () => {
      // Invalidate any reveal still awaiting branch/container layout.
      initialPaneTargetRef.current = null;
    };
  }, [
    embedded,
    paneEntryKey,
    workflow.workflow_permanent_id,
    schedulePaneSettle,
  ]);

  // Final node measurements can arrive after the pane's own resize. Keep the
  // entry target centered through those passes, until the user takes control.
  useEffect(() => {
    if (embedded) schedulePaneSettle();
  }, [embedded, nodes, layoutPhase, nodesInitialized, schedulePaneSettle]);

  // Pane-set/order changes and committed divider resizes (drag release,
  // double-click reset, keyboard step) are explicit recenter triggers: they
  // shift the canvas without tripping the stranded threshold, but the flow
  // should read as centered again once the layout settles. Live drags never
  // re-fit per frame — widths only commit to the store on release.
  const prevPaneLayoutKeyRef = useRef(paneLayoutKey);
  useEffect(() => {
    if (!embedded || paneLayoutKey === undefined) {
      return;
    }
    if (prevPaneLayoutKeyRef.current === paneLayoutKey) {
      return;
    }
    prevPaneLayoutKeyRef.current = paneLayoutKey;
    pendingPaneRecenterRef.current = true;
    paneLayoutChangedAtRef.current = Date.now();
    schedulePaneSettle();
  }, [embedded, paneLayoutKey, schedulePaneSettle]);

  useEffect(() => {
    if (!embedded) {
      return;
    }
    const el = editorElementRef.current;
    if (!el) {
      return;
    }
    const initialFit = (size: { width: number; height: number }) => {
      if (!layoutSettledRef.current) return;
      if (!initialPaneTargetRef.current) {
        const currentNodes = reactFlowInstance.getNodes() as Array<AppNode>;
        const selectedId = useWorkflowPanelStore.getState().selectedBlockId;
        const node =
          currentNodes.find(
            (candidate) =>
              candidate.id === selectedId && isWorkflowBlockNode(candidate),
          ) ??
          currentNodes.find(
            (candidate) => candidate.type === "start" && !candidate.parentId,
          );
        if (!node) return;
        const target = {
          nodeId: node.id,
          fitWidth: !isWorkflowBlockNode(node),
          ready: false,
          interactionAt: initialPaneInteractionAtRef.current,
        };
        initialPaneTargetRef.current = target;
        const isCurrent = () =>
          initialPaneTargetRef.current === target &&
          lastCanvasInteractionAtRef.current === target.interactionAt;
        const reveal = async () => {
          if (isWorkflowBlockNode(node)) {
            await focusBlockForSearch(node.id, isCurrent);
          }
          if (!isCurrent()) return;
          // focusBlockTarget expands the selected block last. Wait again for
          // that expansion's measurements, including nested absolute positions.
          await waitForNodeSettle(node.id, {
            getNodes: () =>
              isCurrent()
                ? (reactFlowInstance.getNodes() as Array<AppNode>)
                : [],
            getInternalNode: (id) => reactFlowInstance.getInternalNode(id),
            isRelayoutPending: () =>
              isLayoutingRef.current ||
              collapseRelayoutBeforeDebounceRef.current ||
              debouncedLayoutForDimensions.isPending(),
          });
          if (!isCurrent()) return;
          target.ready = true;
          schedulePaneSettle();
        };
        void reveal();
        return;
      }
      if (
        isLayoutingRef.current ||
        collapseRelayoutBeforeDebounceRef.current ||
        debouncedLayoutForDimensions.isPending()
      ) {
        schedulePaneSettle();
        return;
      }
      if (!centerEntryTarget(size)) return;
      hasInitialPaneFitRef.current = true;
      pendingPaneRecenterRef.current = false;
      lastPaneSizeRef.current = size;
    };
    const paneRecenter = (size: { width: number; height: number }) => {
      lastPaneSizeRef.current = size;
      // A deliberate pan/zoom after the layout change wins over the recenter.
      if (lastCanvasInteractionAtRef.current > paneLayoutChangedAtRef.current) {
        return;
      }
      runPaneRecenter(size);
    };
    const strandedRefit = (size: { width: number; height: number }) => {
      const prev = lastPaneSizeRef.current;
      if (prev && !isMeaningfulPaneResize(prev, size)) {
        return;
      }
      lastPaneSizeRef.current = size;
      const visibleNodes = reactFlowInstance
        .getNodes()
        .filter((node) => !node.hidden);
      if (visibleNodes.length === 0) {
        return;
      }
      const stranded = isViewportStranded({
        pane: size,
        viewport: reactFlowInstance.getViewport(),
        bounds: getNodesBounds(visibleNodes),
      });
      if (stranded) {
        runFitView({ duration: paneRefitDuration() });
      }
    };
    const settle = () => {
      const rect = el.getBoundingClientRect();
      if (rect.width === 0 || rect.height === 0) {
        return;
      }
      const size = { width: rect.width, height: rect.height };
      const target = initialPaneTargetRef.current;
      if (
        (!hasInitialPaneFitRef.current || target) &&
        lastCanvasInteractionAtRef.current !==
          initialPaneInteractionAtRef.current
      ) {
        // A user gesture also cancels an entry reveal that is still waiting.
        initialPaneTargetRef.current = null;
        hasInitialPaneFitRef.current = true;
        // Do not treat cancellation during entry as a stranded resize.
        lastPaneSizeRef.current = size;
      }
      if (!hasInitialPaneFitRef.current) {
        initialFit(size);
        return;
      }
      if (initialPaneTargetRef.current) {
        // Initial pane-key effects must not replace the entry view (a chosen
        // block's center, or Start at the width fit) with a pane recenter.
        initialFit(size);
        return;
      }
      if (pendingPaneRecenterRef.current) {
        pendingPaneRecenterRef.current = false;
        paneRecenter(size);
        return;
      }
      strandedRefit(size);
    };
    paneSettleRef.current = settle;
    schedulePaneSettle();
    const markInteraction = () => {
      lastCanvasInteractionAtRef.current = Date.now();
    };
    el.addEventListener("wheel", markInteraction, {
      capture: true,
      passive: true,
    });
    el.addEventListener("pointerdown", markInteraction, { capture: true });
    // Click also covers keyboard activation without intercepting key presses.
    el.addEventListener("click", markInteraction, { capture: true });
    const observer = new ResizeObserver(() => {
      schedulePaneSettle();
    });
    observer.observe(el);
    return () => {
      observer.disconnect();
      el.removeEventListener("click", markInteraction, { capture: true });
      el.removeEventListener("wheel", markInteraction, { capture: true });
      el.removeEventListener("pointerdown", markInteraction, {
        capture: true,
      });
      paneSettleRef.current = null;
      if (paneSettleTimerRef.current !== null) {
        window.clearTimeout(paneSettleTimerRef.current);
        paneSettleTimerRef.current = null;
      }
    };
  }, [
    embedded,
    reactFlowInstance,
    runFitView,
    runPaneRecenter,
    centerEntryTarget,
    focusBlockForSearch,
    debouncedLayoutForDimensions,
    schedulePaneSettle,
  ]);

  const zoomLock = 1 as const;
  const yLockMax = 140 as const;

  /**
   * Locks the x position of the flow to an ideal x based on the ideal width
   * of the flow. The ideal width is derived from the widest block type in
   * the canvas (loop / conditional / http_request) so the chain stays
   * visually centred regardless of which block types are present.
   */
  const getXLock = () => {
    const rect = editorElementRef.current?.getBoundingClientRect();

    if (!rect) {
      return 24;
    }

    const width = rect.width;
    const hasLoopBlock = nodes.some((node) => node.type === "loop");
    const hasHttpBlock = nodes.some((node) => node.type === "http_request");
    // Magic widths must be kept in sync with the actual rendered block
    // widths; introducing a wider block type without updating this
    // ladder will silently mis-centre the canvas.
    const idealWidth = hasHttpBlock ? 580 : hasLoopBlock ? 498 : 475;
    const split = (width - idealWidth) / 2;

    // Shift left by half the left panel so the locked position matches the
    // page-centered fit (see runFitView).
    return Math.max(24, split - centerOffsetX / 2);
  };

  useOnChange(debugStore.isDebugMode, (newValue) => {
    const xLock = getXLock();

    if (newValue) {
      const currentY = reactFlowInstance.getViewport().y;
      reactFlowInstance.setViewport({ x: xLock, y: currentY, zoom: zoomLock });
    }
  });

  const constrainPan = (viewport: Viewport) => {
    if (fitViewInProgressRef.current) return;
    const y = viewport.y;
    const yLockMin = nodes.reduce(
      (acc, node) => {
        const nodeBottom = node.position.y + (node.height ?? 0);
        if (nodeBottom > acc.value) {
          return { value: nodeBottom };
        }
        return acc;
      },
      { value: -Infinity },
    );
    const yLockMinValue = yLockMin.value;
    const xLock = getXLock();
    const newY = Math.max(-yLockMinValue + yLockMax, Math.min(yLockMax, y));

    // avoid infinite recursion with onMove
    if (
      viewport.x !== xLock ||
      viewport.y !== newY ||
      viewport.zoom !== zoomLock
    ) {
      reactFlowInstance.setViewport({
        x: xLock,
        y: newY,
        zoom: zoomLock,
      });
    }
  };

  // Memoize the context value so every FlowRenderer re-render doesn't
  // allocate a fresh object and re-fire every `useWorkflowScopeId` /
  // `useWorkflowScopeReadOnly` consumer (one per block node, plus the
  // collapse-store hook).
  const workflowScopeValue = useMemo(
    () => ({
      workflowId: workflow.workflow_permanent_id ?? null,
      readOnly,
      locked: !graphEditable,
    }),
    [workflow.workflow_permanent_id, readOnly, graphEditable],
  );

  return (
    <WorkflowScopeContext.Provider value={workflowScopeValue}>
      <div
        data-tour="editor-canvas"
        className={cn("workflow-editor-shell relative h-full w-full", {
          "react-flow--pre-layout": layoutPhase === "pre-layout",
          "react-flow--initial-load":
            layoutPhase === "initial-load" || layoutPhase === "pre-layout",
        })}
        style={{ zIndex }}
        onMouseDownCapture={() => onMouseDownCapture?.()}
      >
        {layoutPhase === "pre-layout" && (
          <div className="absolute inset-0 z-50 flex items-center justify-center bg-background">
            <div className="animate-pulse">
              <LogoMinimized />
            </div>
          </div>
        )}
        <Dialog
          open={blocker.state === "blocked"}
          onOpenChange={(open) => {
            if (!open) {
              captureUnsavedResolution("stay");
              blockerExit.reset();
            }
          }}
        >
          <DialogContent>
            <DialogHeader>
              <DialogTitle>
                {pendingGoalChanges.length === 0
                  ? "Unsaved Changes"
                  : pendingGoalChanges.length === 1
                    ? "New Goal not applied"
                    : "New Goals not applied"}
              </DialogTitle>
              <DialogDescription>
                {pendingGoalChanges.length > 0
                  ? `${pendingGoalChanges
                      .map((change) => `“${change.label}”`)
                      .join(", ")} ${
                      pendingGoalChanges.length === 1
                        ? "has a new Goal it doesn't follow yet. Apply it"
                        : "have new Goals they don't follow yet. Apply them"
                    } first, or continue with the last saved version.`
                  : leaveSaveReason ||
                    "Your workflow has unsaved changes. Do you want to save them before leaving?"}
              </DialogDescription>
            </DialogHeader>
            <WorkflowChangesList changes={unsavedChangeSummary} />
            <DialogFooter>
              <Button
                variant="secondary"
                onClick={() => {
                  captureUnsavedResolution("discard");
                  useWorkflowTitleStore
                    .getState()
                    .clearEmberMetadata(workflow.workflow_permanent_id);
                  blockerExit.proceed();
                }}
              >
                Continue without saving
              </Button>
              {pendingGoalChanges.length > 0 ? (
                <Button
                  onClick={() => {
                    captureUnsavedResolution("apply_goal");
                    blockerExit.reset();
                    applyPendingGoalChanges();
                  }}
                >
                  {pendingGoalChanges.length === 1
                    ? "Apply new Goal"
                    : "Apply new Goals"}
                </Button>
              ) : (
                <Button
                  onClick={() => {
                    handleSave().then((ok) => {
                      if (ok) {
                        captureUnsavedResolution("save");
                        blockerExit.proceed();
                      }
                    });
                  }}
                  disabled={
                    workflowChangesStore.saveIsPending ||
                    Boolean(leaveSaveReason)
                  }
                >
                  {workflowChangesStore.saveIsPending && (
                    <ReloadIcon className="mr-2 h-4 w-4 animate-spin" />
                  )}
                  Save changes
                </Button>
              )}
            </DialogFooter>
          </DialogContent>
        </Dialog>
        <BlockActionContext.Provider
          value={{
            // Read-only canvases (WorkflowComparisonPanel) must not expose
            // mutation callbacks. NodeHeader's transmute / delete menus
            // would otherwise still drive real edits
            // and flip `setHasChanges(true)` on the main editor's store
            // while the user is only inspecting versions.
            requestDeleteNodeCallback: readOnly ? () => {} : requestDeleteNode,
            duplicateNodeCallback: readOnly ? () => {} : duplicateNodeCallback,
            // setTimeout(..., 0) escapes the Radix dropdown's pointer-event
            // lockout: a synchronous mutation inside the menu's onSelect
            // races the menu's close animation and re-renders nodes while
            // Radix still owns focus, swallowing the click.
            transmuteNodeCallback: readOnly
              ? () => {}
              : (id: string, nodeName: string) =>
                  setTimeout(() => transmuteNode(id, nodeName), 0),
          }}
        >
          <DndContext
            sensors={dndSensors}
            collisionDetection={collisionDetection}
            onDragStart={onDndDragStart}
            onDragOver={onDndDragOver}
            onDragEnd={onDndDragEnd}
            onDragCancel={onDndDragCancel}
            accessibility={{
              announcements: dndAnnouncements,
              screenReaderInstructions: SCREEN_READER_INSTRUCTIONS,
            }}
          >
            <PoliteDndLiveRegionPolicy />
            <SortableBlockScope
              scope={TOP_LEVEL_SCOPE}
              items={topLevelSortableIds}
            >
              {loopScopes.map(({ scope, items }) => (
                <SortableBlockScope
                  key={scope.parentId ?? "__root__"}
                  scope={scope}
                  items={items}
                />
              ))}
              {conditionalBranchScopes.map(({ scope, items }) => (
                <SortableBlockScope
                  key={getScopeKey(scope)}
                  scope={scope}
                  items={items}
                />
              ))}
              <WorkflowNoteReadersProvider readers={noteReaders}>
                <ReactFlow
                  {...(showDoc ? { inert: "" } : {})}
                  ref={editorElementRef}
                  nodes={nodes}
                  edges={edges}
                  onNodesChange={(incomingChanges) => {
                    const changes = filterWorkflowChanges(incomingChanges);
                    if (changes.length === 0) return;
                    const hasStructuralChange =
                      changes.some(isWorkflowMutation);

                    // A genuine structural edit re-arms the convergence budget so
                    // a real resize that follows isn't starved by a prior loop.
                    if (hasStructuralChange) {
                      resetDimensionConvergence(
                        dimensionConvergenceRef.current,
                      );
                    }

                    const dimensionChanges = changes.filter(
                      (change): change is NodeDimensionChange =>
                        change.type === "dimensions",
                    );

                    // Canvases without the Ember lock drop mid-layout changes to avoid the React #185 loop;
                    // Ember-locked ones queue one relayout.
                    if (
                      dimensionChanges.length > 0 &&
                      (!isLayoutingRef.current || isEmberOnlyLock())
                    ) {
                      const { nodes: tempNodes, shouldLayout } =
                        processDimensionChanges(
                          nodes,
                          dimensionChanges,
                          dimensionConvergenceRef.current,
                        );

                      if (shouldLayout && isLayoutingRef.current) {
                        relayoutAfterLayoutingRef.current = true;
                      } else if (shouldLayout) {
                        queueDimensionLayout(tempNodes, edges);
                      }
                    }

                    // Only track changes after initial load is complete and not during internal updates
                    // (e.g., switching conditional branches which is UI state, not workflow data)
                    // Use getState() to get real-time value (not stale closure from render time)
                    const internalUpdateCount =
                      useWorkflowHasChangesStore.getState().internalUpdateCount;
                    if (
                      !readOnly &&
                      !isInitialLoadRef.current &&
                      internalUpdateCount === 0 &&
                      changesIncludeWorkflowEdit(changes, nodes)
                    ) {
                      workflowChangesStore.setHasChanges(true);
                    }

                    onNodesChange(changes);
                  }}
                  onEdgesChange={onEdgesChange}
                  onNodeClick={(_event, node) => {
                    if (readOnly) {
                      return;
                    }
                    // Allow workflow blocks AND the root Start node (workflow
                    // settings) to open the sidebar. Skip the NodeAdder
                    // ("+" button) and Start nodes nested inside loop /
                    // conditional containers - those are layout-only.
                    const appNode = node as AppNode;
                    const isWorkflowSettingsStart =
                      appNode.type === "start" &&
                      appNode.data.withWorkflowSettings;
                    if (
                      !isWorkflowBlockNode(appNode) &&
                      !isWorkflowSettingsStart
                    ) {
                      return;
                    }
                    setSelectedBlockId(node.id);
                    // Studio's embedded editor uses build mode, so a block click
                    // reveals its inline editor (the header chevron collapses it).
                    if (embedded && isWorkflowBlockNode(appNode)) {
                      useNodeCollapseStore
                        .getState()
                        .expandBlock(
                          workflow.workflow_permanent_id ?? "__global__",
                          appNode.data.label,
                        );
                    }
                    // The start node's inline editor is its settings accordion.
                    if (embedded && isWorkflowSettingsStart) {
                      window.dispatchEvent(
                        new Event(OPEN_WORKFLOW_SETTINGS_EVENT),
                      );
                    }
                  }}
                  onPaneClick={() => {
                    if (readOnly) {
                      return;
                    }
                    // Studio: keep the persistent settings panel mounted on a
                    // canvas click instead of deselecting (which would hide it).
                    if (!embedded) {
                      setSelectedBlockId(null);
                    }
                  }}
                  nodeTypes={nodeTypes}
                  edgeTypes={edgeTypes}
                  // colorMode="dark"
                  fitView={!embedded}
                  fitViewOptions={{
                    maxZoom: 1,
                  }}
                  // Keep off-viewport workflow nodes mounted: dnd-kit sortable
                  // drop targets register from mounted node components, so React
                  // Flow virtualization would make long-chain reorder targets
                  // disappear until scrolled into view.
                  deleteKeyCode={null}
                  onMove={(_, viewport) => {
                    if (flowIsConstrained && shouldConstrainPan) {
                      constrainPan(viewport);
                    }
                  }}
                  maxZoom={flowIsConstrained ? 1 : 2}
                  minZoom={flowIsConstrained ? 1 : START_ANCHOR_MIN_ZOOM}
                  panOnDrag={true}
                  panOnScroll={true}
                  panOnScrollMode={PanOnScrollMode.Vertical}
                  zoomOnDoubleClick={false}
                  zoomOnPinch={!flowIsConstrained}
                  zoomOnScroll={!flowIsConstrained}
                >
                  {!hideBackground && (
                    <Background
                      variant={BackgroundVariant.Dots}
                      bgColor={
                        embedded
                          ? "hsl(var(--slate-elevation-1))"
                          : "hsl(var(--background))"
                      }
                    />
                  )}
                  {!readOnly && (
                    <Controls
                      position="bottom-left"
                      showZoom={false}
                      showFitView={false}
                      showInteractive={false}
                    >
                      <UndoControl />
                      <RedoControl />
                      {showZoomControls && (
                        <>
                          <ZoomInControl />
                          <ZoomOutControl />
                        </>
                      )}
                      <FitViewControl onClick={() => runFitView()} />
                      <ToggleInteractivityControl />
                      <GlobalCollapseControl />
                    </Controls>
                  )}
                  {/*
                  Studio-only: the jumps land on the pane-fit anchor
                  viewports, which are the embedded pane's policy; the legacy
                  editors keep whole-graph fitView and the debugger pins the
                  viewport (constrainPan), so both are excluded. Mounted only
                  once the initial layout settled so pre-layout bounds can't
                  flash the buttons.
                */}
                  {embedded &&
                    !readOnly &&
                    !flowIsConstrained &&
                    layoutPhase === "ready" && (
                      <FlowJumpControls nodes={nodes} />
                    )}
                </ReactFlow>
              </WorkflowNoteReadersProvider>
            </SortableBlockScope>
            {/*
            The overlay portals a label-only ghost out of the ReactFlow
            DOM so the user sees what they are dragging even as the
            original node fades to 40% in place. `dropAnimation={null}`
            keeps the drop instant: the atomic rewire in `onDndDragEnd`
            repositions the real node, and animating the ghost toward a
            stale location would flash a misaligned preview. The ghost
            is label-only (no full node render) because the real
            `.react-flow__node` DOM depends on RF's transform context
            that the overlay portal does not share.
          */}
            <DropPositionIndicator state={dropIndicator} />
            {/*
            Sidebar is rendered as a sibling of the ReactFlow canvas
            inside the FlowRenderer wrapper so it inherits the editor's
            height and React Flow context (the sidebar reads the
            selected node via useReactFlow). It mounts conditionally
            based on `selectedBlockId` and unmounts when null. Skipped
            entirely in read-only mode so comparison canvases never
            expose the editable block form.
          */}
            {!readOnly && !showDoc && (
              <BlockConfigSidebar onAddNode={onAddNode} embedded={embedded} />
            )}
            {!readOnly && (
              <div
                data-tour="sidebar-region"
                className="pointer-events-none absolute bottom-6 right-6 top-8"
                style={{ width: 320 }}
              />
            )}
            <DragOverlay dropAnimation={null}>
              {(() => {
                if (!activeDragId) return null;
                const activeDragNode = nodes.find((n) => n.id === activeDragId);
                const activeDragLabel =
                  typeof activeDragNode?.data?.label === "string"
                    ? activeDragNode.data.label
                    : null;
                if (!activeDragLabel) return null;
                return (
                  <div className="rounded border border-border bg-slate-elevation3 px-3 py-2 text-sm text-foreground opacity-90 shadow-lg dark:border-slate-500">
                    {activeDragLabel}
                  </div>
                );
              })()}
            </DragOverlay>
          </DndContext>
          {showDoc && (
            <WorkflowDocEditor
              nodes={nodes}
              edges={edges}
              edits={{
                apply: (next) => {
                  if (readOnly) return;
                  useWorkflowHistoryAccessStore.getState().captureImmediately();
                  workflowChangesStore.setHasChanges(true);
                  doLayout(next.nodes, next.edges);
                },
                update: (change) => {
                  if (readOnly) return;
                  workflowChangesStore.setHasChanges(true);
                  setNodes(change);
                },
                // Like the canvas: the history's debounce records a new step and its layout as one undo step.
                addStep: (props) => {
                  if (readOnly || !onAddNode) return null;
                  return onAddNode(props) ?? null;
                },
                duplicate: (id) => {
                  if (readOnly) return;
                  duplicateNode(id);
                },
              }}
            />
          )}
        </BlockActionContext.Provider>
      </div>
    </WorkflowScopeContext.Provider>
  );
}

export { FlowRenderer, type Props as FlowRendererProps };
