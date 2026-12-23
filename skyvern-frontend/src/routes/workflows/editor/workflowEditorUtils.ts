import type { WorkflowSaveData } from "@/store/WorkflowHasChangesStore";
import { useWorkflowTitleStore } from "@/store/WorkflowTitleStore";
import { convertToParametersYAML } from "./utils";
import { buildWorkflowSaveRequest } from "./workflowYamlDocument";
import { normalizeRetryPolicy } from "./nodes/StartNode/retryPolicyUtils";
import { apiWorkflowToSettings } from "./apiWorkflowToSettings";
import Dagre from "@dagrejs/dagre";
import type { QueryClient } from "@tanstack/react-query";
import { queryClient as appQueryClient } from "@/api/QueryClient";
import { integrationCatalogQueryOptions } from "@/hooks/useIntegrationCatalogQuery";
import type { ActiveOrgId } from "@/store/ActiveOrgContext";
import {
  applyNodeChanges,
  applyEdgeChanges,
  type NodeChange,
  type EdgeChange,
  type Node,
  Edge,
} from "@xyflow/react";
import {
  useCallback,
  useLayoutEffect,
  useRef,
  useState,
  type Dispatch,
  type SetStateAction,
} from "react";
import {
  reconcileYamlDraftAfterGraphChange,
  refuseMutationDuringYamlCommit,
  filterWorkflowChanges,
  isWorkflowMutation,
  useWorkflowYamlEditorStore,
} from "@/store/WorkflowYamlEditorStore";
import { nanoid } from "nanoid";

import { TSON } from "@/util/tson";
import { getJsonParseErrorDetail } from "@/util/jsonParseError";

import {
  WorkflowParameterTypes,
  WorkflowParameterValueType,
  BranchCriteriaTypes,
  debuggableWorkflowBlockTypes,
  type AWSSecretParameter,
  type BranchCondition,
  type BranchCriteriaType,
  type OutputParameter,
  type Parameter,
  type WorkflowApiResponse,
  type WorkflowBlock,
  type WorkflowBlockDocFields,
  type WorkflowSettings,
  type ConditionalBlock,
  type ForLoopBlock,
  type WhileLoopBlock,
  type WorkflowModel,
  isNestedLoopWorkflowBlock,
} from "../types/workflowTypes";
import {
  ActionBlockYAML,
  AgentStepBlockYAML,
  BlockYAML,
  CodeBlockYAML,
  ConditionalBlockYAML,
  DataExportBlockYAML,
  DownloadToS3BlockYAML,
  FileUrlParserBlockYAML,
  ForLoopBlockYAML,
  WhileLoopBlockYAML,
  ParameterYAML,
  SendEmailBlockYAML,
  TaskBlockYAML,
  TextPromptBlockYAML,
  UploadToS3BlockYAML,
  ValidationBlockYAML,
  HumanInteractionBlockYAML,
  NavigationBlockYAML,
  WorkflowCreateYAMLRequest,
  ExtractionBlockYAML,
  LoginBlockYAML,
  TerminateBlockYAML,
  ComputerUseBlockYAML,
  WaitBlockYAML,
  FileDownloadBlockYAML,
  PDFParserBlockYAML,
  Taskv2BlockYAML,
  URLBlockYAML,
  FileUploadBlockYAML,
  HttpRequestBlockYAML,
  WebSearchBlockYAML,
  PrintPageBlockYAML,
  WorkflowTriggerBlockYAML,
  EmailInboxBlockYAML,
  GoogleSheetsReadBlockYAML,
  GoogleSheetsWriteBlockYAML,
  IntegrationActionBlockYAML,
  PowerBIQueryBlockYAML,
  PdfFillBlockYAML,
  SplitPdfBlockYAML,
} from "../types/workflowYamlTypes";
import { EMAIL_BLOCK_SENDER, REACT_FLOW_EDGE_Z_INDEX } from "./constants";
import { ParametersState } from "./types";
import { AppNode, isWorkflowBlockNode, WorkflowBlockNode } from "./nodes";
import {
  codeBlockNodeDefaultData,
  type CodeBlockNodeData,
} from "./nodes/CodeBlockNode/types";
import type {
  CodeEditedBlock,
  GoalSuggestion,
  PendingGoalChange,
} from "@/store/useEmberActionStore";
import { dataExportNodeDefaultData } from "./nodes/DataExportNode/types";
import { downloadNodeDefaultData } from "./nodes/DownloadNode/types";
import {
  isFileParserNode,
  fileParserNodeDefaultData,
} from "./nodes/FileParserNode/types";
import {
  cloneBranchConditions,
  conditionalNodeDefaultData,
  createDefaultBranchConditions,
  ConditionalNode,
  isConditionalNode,
} from "./nodes/ConditionalNode/types";
import {
  isLoopNode,
  LoopNode,
  loopNodeDefaultData,
} from "./nodes/LoopNode/types";
import { NodeAdderNode } from "./nodes/NodeAdderNode/types";
import { sendEmailNodeDefaultData } from "./nodes/SendEmailNode/types";
import {
  isStartNode,
  isWorkflowStartNodeData,
  StartNode,
  StartNodeData,
} from "./nodes/StartNode/types";
import { isTaskNode, taskNodeDefaultData } from "./nodes/TaskNode/types";
import {
  isTextPromptNode,
  textPromptNodeDefaultData,
} from "./nodes/TextPromptNode/types";
import { NodeBaseData } from "./nodes/types";
import { uploadNodeDefaultData } from "./nodes/UploadNode/types";
import {
  isValidationNode,
  validationNodeDefaultData,
} from "./nodes/ValidationNode/types";
import {
  isHumanInteractionNode,
  humanInteractionNodeDefaultData,
} from "./nodes/HumanInteractionNode/types";
import { actionNodeDefaultData, isActionNode } from "./nodes/ActionNode/types";
import {
  isNavigationNode,
  navigationNodeDefaultData,
  MAX_STEPS_DEFAULT,
} from "./nodes/NavigationNode/types";
import {
  extractionExportDataSchemaDefault,
  extractionNodeDefaultData,
  isExtractionNode,
} from "./nodes/ExtractionNode/types";
import { isLoginNode, loginNodeDefaultData } from "./nodes/LoginNode/types";
import {
  isTerminateNode,
  terminateNodeDefaultData,
} from "./nodes/TerminateNode/types";
import {
  computerUseNodeDefaultData,
  isComputerUseNode,
} from "./nodes/ComputerUseNode/types";
import {
  agentStepNodeDefaultData,
  approvedDestinationsFromText,
  approvedDestinationsToText,
  isAgentStepNode,
} from "./nodes/AgentStepNode/types";
import { isWaitNode, waitNodeDefaultData } from "./nodes/WaitNode/types";
import {
  fileDownloadNodeDefaultData,
  isFileDownloadNode,
} from "./nodes/FileDownloadNode/types";
import { ProxyLocation, RunEngine } from "@/api/types";
import {
  isPdfParserNode,
  pdfParserNodeDefaultData,
} from "./nodes/PDFParserNode/types";
import { urlNodeDefaultData } from "./nodes/URLNode/types";
import { fileUploadNodeDefaultData } from "./nodes/FileUploadNode/types";
import {
  httpRequestNodeDefaultData,
  isHttpRequestNode,
} from "./nodes/HttpRequestNode/types";
import {
  validateUrl,
  validateJson,
} from "./nodes/HttpRequestNode/httpValidation";
import { webSearchNodeDefaultData } from "./nodes/WebSearchNode/types";
import { printPageNodeDefaultData } from "./nodes/PrintPageNode/types";
import { validateErrorCodeMapping } from "./validateErrorCodeMapping";
import { analyzeCodeBlockErrorCodes } from "./codeBlockErrorCodeDiagnostics";
import {
  isWorkflowTriggerNode,
  workflowTriggerNodeDefaultData,
} from "./nodes/WorkflowTriggerNode/types";
import {
  emailInboxNodeDefaultData,
  isEmailInboxNode,
} from "./nodes/EmailInboxNode/types";
import { validateEmailInboxNode } from "./nodes/EmailInboxNode/validate";
import {
  googleSheetsReadNodeDefaultData,
  isGoogleSheetsReadNode,
} from "./nodes/GoogleSheetsReadNode/types";
import { validateGoogleSheetsReadNode } from "./nodes/GoogleSheetsReadNode/validate";
import {
  googleSheetsWriteNodeDefaultData,
  isGoogleSheetsWriteNode,
} from "./nodes/GoogleSheetsWriteNode/types";
import { validateGoogleSheetsWriteNode } from "./nodes/GoogleSheetsWriteNode/validate";
import {
  integrationActionNodeDefaultData,
  isIntegrationActionNode,
  type IntegrationCatalogEntryWithActions,
} from "./nodes/IntegrationActionNode/types";
import {
  providerBlockFromStoredEmail,
  storedEmailNodeFor,
} from "./nodes/IntegrationActionNode/emailProviderBlocks";
import { knownAccountBackends } from "./nodes/IntegrationActionNode/knownAccounts";
import { validateIntegrationActionNode } from "./nodes/IntegrationActionNode/validate";
import {
  POWERBI_QUERY_DEFAULT_MAX_ROWS,
  isPowerBIQueryNode,
  powerBIQueryNodeDefaultData,
} from "./nodes/PowerBIQueryNode/types";
import { validatePowerBIQueryNode } from "./nodes/PowerBIQueryNode/validate";
import {
  isPdfFillNode,
  pdfFillNodeDefaultData,
} from "./nodes/PdfFillNode/types";
import { validatePdfFillNode } from "./nodes/PdfFillNode/validate";
import {
  isSplitPdfNode,
  splitPdfNodeDefaultData,
} from "./nodes/SplitPdfNode/types";
import { validateSplitPdfNode } from "./nodes/SplitPdfNode/validate";
import {
  blockDeleteTarget,
  containsJinjaReference,
  descendants,
  getAffectedBlocks,
  removeJinjaReferenceFromNodes,
  replaceJinjaReference,
  SKIP_KEYS_FOR_JINJA_CHECK,
  stripPythonComments,
  transformStringFieldsInObject,
  type AffectedBlock,
} from "./jinjaReferences";
import { resolveDocImages } from "./doc/docImageHandles";
import {
  findFinallyBlockNodeId,
  isBlockFinallyGated,
} from "./sortable/finallyBlockGate";
import {
  type MergeGraph,
  resolveConditionalMergeEdges,
} from "../conditionalMergeEdges";

/** If the trimmed expression is exactly one `{{ ... }}` wrapper, use `jinja2_template`; otherwise `prompt`. */
export function inferBranchCriteriaTypeFromExpression(
  expression: string,
): BranchCriteriaType {
  const stripped = expression.trim();
  const openCount = (stripped.match(/\{\{/g) ?? []).length;
  if (stripped.startsWith("{{") && stripped.endsWith("}}") && openCount === 1) {
    return BranchCriteriaTypes.Jinja2Template;
  }
  return BranchCriteriaTypes.Prompt;
}

type DocFieldsData = Pick<
  NodeBaseData,
  "notes" | "trailingNotes" | "description" | "docImages" | "promptImages"
>;

// Loaded only when set, so a block without them (or with the server's null default)
// saves exactly as it would without these fields.
function docFieldsFromBlock(block: WorkflowBlockDocFields): DocFieldsData {
  return {
    ...(block.notes != null && { notes: block.notes }),
    ...(block.trailing_notes != null && {
      trailingNotes: block.trailing_notes,
    }),
    ...(block.description != null && { description: block.description }),
    ...(block.doc_images != null && { docImages: block.doc_images }),
    ...(block.prompt_images != null && { promptImages: block.prompt_images }),
  };
}

function docFieldsFromNodeData(data: DocFieldsData): WorkflowBlockDocFields {
  // Screenshots still uploading leave the save; a step holding only those saves as if it held none.
  const docImages = data.docImages?.length
    ? resolveDocImages(data.docImages)
    : data.docImages;
  return {
    ...(data.notes != null && { notes: data.notes }),
    ...(data.trailingNotes != null && {
      trailing_notes: data.trailingNotes,
    }),
    ...(data.description != null && { description: data.description }),
    ...(docImages != null &&
      (docImages.length > 0 || !data.docImages?.length) && {
        doc_images: docImages,
      }),
    ...(data.promptImages != null && { prompt_images: data.promptImages }),
  };
}

function buildWhileLoopBlockYAML(args: {
  docFields: WorkflowBlockDocFields;
  label: string;
  continue_on_failure: boolean;
  next_loop_on_failure: boolean;
  next_block_label: string | null;
  ignore_workflow_system_prompt: boolean;
  loop_blocks: Array<BlockYAML>;
  criteria_type: BranchCriteriaType;
  expression: string;
  description: string | null;
}): WhileLoopBlockYAML {
  return {
    block_type: "while_loop",
    label: args.label,
    continue_on_failure: args.continue_on_failure,
    next_loop_on_failure: args.next_loop_on_failure,
    next_block_label: args.next_block_label,
    ignore_workflow_system_prompt: args.ignore_workflow_system_prompt,
    loop_blocks: args.loop_blocks,
    condition: {
      criteria_type: args.criteria_type,
      expression: args.expression,
      description: args.description,
    },
    ...args.docFields,
  };
}

function serializeLoopNodeWhileBranchToYAML(
  node: LoopNode,
  loopChildren: Array<BlockYAML>,
  nextBlockLabel: string | null,
): WhileLoopBlockYAML {
  return buildWhileLoopBlockYAML({
    docFields: docFieldsFromNodeData(node.data),
    label: node.data.label,
    continue_on_failure: node.data.continueOnFailure,
    next_loop_on_failure: node.data.nextLoopOnFailure ?? false,
    next_block_label: nextBlockLabel,
    ignore_workflow_system_prompt:
      node.data.ignoreWorkflowSystemPrompt ?? false,
    loop_blocks: loopChildren,
    criteria_type: node.data.whileConditionCriteriaType,
    expression: node.data.whileConditionExpression,
    description: node.data.whileConditionDescription ?? null,
  });
}

export const NEW_NODE_LABEL_PREFIX = "block_";

// Mirrors the backend settings.WORKFLOW_WAIT_BLOCK_MAX_SEC (30 minutes).
export const WORKFLOW_WAIT_BLOCK_MAX_SEC = 30 * 60;

function serializeSecretResponsePaths(
  secretResponsePaths: Array<string>,
): Array<string> | null {
  const normalized = secretResponsePaths
    .map((path) => path.trim())
    .filter(Boolean);
  return normalized.length > 0 ? normalized : null;
}

type ConditionalEdgeData = {
  conditionalNodeId?: string;
  conditionalBranchId?: string;
};

function layoutUtil(
  nodes: Array<AppNode>,
  edges: Array<Edge>,
  options: Dagre.configUnion = {},
  allNodes?: Array<AppNode>,
  heightOverrides?: Map<string, number>,
): { nodes: Array<AppNode>; edges: Array<Edge> } {
  const g = new Dagre.graphlib.Graph().setDefaultEdgeLabel(() => ({}));
  g.setGraph({ rankdir: "TB", ...options });

  edges.forEach((edge) => g.setEdge(edge.source, edge.target));
  nodes.forEach((node) => {
    let width = measuredOr(node.measured?.width, DEFAULT_BLOCK_WIDTH);
    let height =
      heightOverrides?.get(node.id) ??
      measuredOr(node.measured?.height, DEFAULT_BLOCK_HEIGHT);

    if (
      (node.type === "loop" || node.type === "conditional") &&
      !node.measured?.width
    ) {
      width = getLoopNodeWidth(node, allNodes ?? nodes);
      if (!heightOverrides?.has(node.id)) {
        height = 300;
      }
    }

    g.setNode(node.id, {
      ...node,
      width,
      height,
    });
  });

  Dagre.layout(g);

  return {
    nodes: nodes.map((node) => {
      const dagreNode = g.node(node.id);
      // Use the same dimensions that were fed to Dagre so center-to-topleft
      // conversion is consistent with the layout.
      const nodeWidth = dagreNode.width as number;
      const nodeHeight = dagreNode.height as number;
      const x = dagreNode.x - nodeWidth / 2;
      const y = dagreNode.y - nodeHeight / 2;

      return { ...node, position: { x, y } };
    }),
    edges,
  };
}

/**
 * Updates visibility for a node and all its descendants.
 * When hiding, hides everything in a single pass.
 * When showing, processes top-down (parents before children) so that each
 * node's visibility decision can read its parent conditional's already-resolved
 * visibility. This is critical for deeply nested conditionals: a child should
 * only be shown if its parent conditional is visible AND its branch is active.
 */
export function updateNodeAndDescendantsVisibility(
  nodes: Array<AppNode>,
  nodeId: string,
  shouldHide: boolean,
): Array<AppNode> {
  const nodeDescendants = descendants(nodes, nodeId);
  const descendantIds = new Set([nodeId, ...nodeDescendants.map((n) => n.id)]);

  // When hiding, all descendants are hidden — single pass is fine
  if (shouldHide) {
    return nodes.map((node) => {
      if (!descendantIds.has(node.id)) return node;
      return { ...node, hidden: true };
    });
  }

  // When showing, process top-down so parent visibility is resolved before
  // children. descendants() returns in parent-first order (parents appear
  // before their children in the array).
  const result = [...nodes];
  const indexById = new Map(result.map((n, i) => [n.id, i]));

  // Show the root node
  const rootIdx = indexById.get(nodeId);
  if (rootIdx !== undefined) {
    result[rootIdx] = { ...result[rootIdx]!, hidden: false };
  }

  // Process descendants in parent-first order, reading from `result`
  // which reflects visibility decisions made for earlier (parent) nodes.
  for (const desc of nodeDescendants) {
    const idx = indexById.get(desc.id);
    if (idx === undefined) continue;

    const node = result[idx]!;

    // Workflow block nodes inside a conditional: check parent conditional
    if (isWorkflowBlockNode(node) && node.data.conditionalNodeId) {
      const conditionalIdx = indexById.get(node.data.conditionalNodeId);
      const conditionalNode =
        conditionalIdx !== undefined ? result[conditionalIdx] : undefined;

      if (conditionalNode && isWorkflowBlockNode(conditionalNode)) {
        // If parent conditional is hidden, hide this node too
        if (conditionalNode.hidden) {
          result[idx] = { ...node, hidden: true };
          continue;
        }

        const conditionalData = conditionalNode.data as {
          activeBranchId?: string | null;
        };
        const activeBranchId = conditionalData.activeBranchId;
        const shouldShow = node.data.conditionalBranchId === activeBranchId;
        result[idx] = { ...node, hidden: !shouldShow };
        continue;
      }
    }

    // Non-workflow-block nodes (start, adder): inherit parent's visibility
    if (node.parentId) {
      const parentIdx = indexById.get(node.parentId);
      const parentNode =
        parentIdx !== undefined ? result[parentIdx] : undefined;
      if (parentNode) {
        result[idx] = { ...node, hidden: parentNode.hidden ?? false };
        continue;
      }
    }

    // Default: show the node
    result[idx] = { ...node, hidden: false };
  }

  return result;
}

// w-[30rem] = 480px - the standard width for leaf block cards.
const DEFAULT_BLOCK_WIDTH = 480;
// Approximate rendered height of a typical leaf block card (header + one field + padding).
const DEFAULT_BLOCK_HEIGHT = 200;

function measuredOr(value: number | undefined, fallback: number): number {
  return value && value > 0 ? value : fallback;
}

export function getLoopNodeWidth(node: AppNode, nodes: Array<AppNode>): number {
  const maxNesting = maxNestingLevel(nodes);
  const nestingLevel = getNestingLevel(node, nodes);
  return 450 + (maxNesting - nestingLevel) * 50;
}

function maxNestingLevel(nodes: Array<AppNode>): number {
  return Math.max(...nodes.map((node) => getNestingLevel(node, nodes)));
}

function getNestingLevel(node: AppNode, nodes: Array<AppNode>): number {
  let level = 0;
  let current = nodes.find((n) => n.id === node.parentId);
  while (current) {
    level++;
    current = nodes.find((n) => n.id === current?.parentId);
  }
  return level;
}

// Extra margin to add when a block is being debugged and shows the status row
const TARGETTED_BLOCK_EXTRA_MARGIN = 48;

function layout(
  nodes: Array<AppNode>,
  edges: Array<Edge>,
  targettedBlockLabel?: string,
): { nodes: Array<AppNode>; edges: Array<Edge> } {
  // Computed heights for containers after laying out their children.
  // Propagated to parent layouts so Dagre uses accurate heights instead
  // of stale measured values from the previous render cycle.
  const computedHeights = new Map<string, number>();

  // Collect all container nodes (loops + conditionals), sorted deepest
  // first so child containers are laid out before their parents.
  const containerNodes = nodes.filter(
    (node) =>
      (node.type === "loop" || node.type === "conditional") && !node.hidden,
  );
  containerNodes.sort((a, b) => {
    return getNestingLevel(b, nodes) - getNestingLevel(a, nodes);
  });

  const containerChildrenMap = new Map<string, Array<AppNode>>();

  containerNodes.forEach((node) => {
    const childNodes = nodes.filter((n) => n.parentId === node.id && !n.hidden);
    const childNodeIds = new Set(childNodes.map((child) => child.id));

    const childEdges = edges.filter(
      (edge) => childNodeIds.has(edge.source) && childNodeIds.has(edge.target),
    );

    const containerWidth =
      node.type === "loop" || node.type === "conditional"
        ? getLoopNodeWidth(node, nodes)
        : DEFAULT_BLOCK_WIDTH;

    const maxChildWidth = Math.max(
      ...childNodes.map((child) =>
        child.type === "loop" || child.type === "conditional"
          ? getLoopNodeWidth(child, nodes)
          : measuredOr(child.measured?.width, DEFAULT_BLOCK_WIDTH),
      ),
    );

    const childNodesWithResetPositions = childNodes.map((n) => ({
      ...n,
      position: { x: 0, y: 0 },
    }));

    const nodeLabel = isWorkflowBlockNode(node) ? node.data.label : undefined;
    const isTargetted =
      targettedBlockLabel && nodeLabel === targettedBlockLabel;

    let baseMargin: number;
    if (node.type === "loop" && isLoopNode(node)) {
      const headerHeight = node.data._headerHeight;
      baseMargin = headerHeight ? headerHeight + 28 : 225;
      if (isTargetted && !headerHeight) {
        baseMargin += TARGETTED_BLOCK_EXTRA_MARGIN;
      }
    } else if (node.type === "conditional" && isConditionalNode(node)) {
      const headerHeight = node.data._headerHeight;
      baseMargin = headerHeight ? headerHeight + 28 : 225;
      if (isTargetted && !headerHeight) {
        baseMargin += TARGETTED_BLOCK_EXTRA_MARGIN;
      }
    } else {
      baseMargin = 225;
    }

    const layouted = layoutUtil(
      childNodesWithResetPositions,
      childEdges,
      {
        marginx: (containerWidth - maxChildWidth) / 2,
        marginy: baseMargin,
      },
      nodes,
      computedHeights,
    );

    const centeredChildren = layouted.nodes.map((n) => {
      const nodeWidth =
        (n.type === "loop" || n.type === "conditional") && !n.measured?.width
          ? getLoopNodeWidth(n, nodes)
          : measuredOr(n.measured?.width, DEFAULT_BLOCK_WIDTH);
      return {
        ...n,
        position: {
          x: (containerWidth - nodeWidth) / 2,
          y: n.position.y,
        },
      };
    });

    containerChildrenMap.set(node.id, centeredChildren);

    // Only override the container's height when it has visible children.
    // Collapsed containers have all children hidden; their measured.height
    // (the collapsed card) is already correct and must not be replaced.
    if (centeredChildren.length > 0) {
      let maxChildBottom = 0;
      for (const child of centeredChildren) {
        const childHeight =
          computedHeights.get(child.id) ??
          measuredOr(child.measured?.height, DEFAULT_BLOCK_HEIGHT);
        const bottom = child.position.y + childHeight;
        if (bottom > maxChildBottom) {
          maxChildBottom = bottom;
        }
      }
      computedHeights.set(node.id, maxChildBottom + 24);
    }
  });

  const topLevelNodes = nodes.filter((node) => !node.parentId && !node.hidden);
  const topLevelNodeIds = new Set(topLevelNodes.map((node) => node.id));

  // Include edges even if marked hidden, as long as both nodes are visible
  const layoutEdges = edges.filter(
    (edge) =>
      topLevelNodeIds.has(edge.source) && topLevelNodeIds.has(edge.target),
  );

  const syntheticEdges: Array<Edge> = [];
  nodes.forEach((node) => {
    if (node.type !== "conditional" || node.hidden) {
      return;
    }
    const mergeTargetId = findConditionalMergeTargetId(node.id, nodes, edges);
    if (
      mergeTargetId &&
      topLevelNodeIds.has(mergeTargetId) &&
      !nodes.find((n) => n.id === mergeTargetId)?.hidden
    ) {
      syntheticEdges.push({
        id: `conditional-layout-${node.id}-${mergeTargetId}`,
        source: node.id,
        target: mergeTargetId,
        type: "edgeWithAddButton",
        style: { strokeWidth: 0 },
        selectable: false,
      });
    }
  });

  const topLevelNodesLayout = layoutUtil(
    topLevelNodes,
    layoutEdges.concat(syntheticEdges),
    {},
    nodes,
    computedHeights,
  );

  // Collect all hidden nodes to preserve them
  const hiddenNodes = nodes.filter((node) => node.hidden);

  // Combine all layouted nodes and sort by nesting depth to ensure parents come before children
  const allContainerChildren: Array<AppNode> = [];
  for (const children of containerChildrenMap.values()) {
    allContainerChildren.push(...children);
  }
  const allLayoutedNodes =
    topLevelNodesLayout.nodes.concat(allContainerChildren);

  // Sort by depth: top-level first, then depth-1, depth-2, etc.
  const nodeDepths = new Map<string, number>();
  const computeDepth = (nodeId: string): number => {
    if (nodeDepths.has(nodeId)) {
      return nodeDepths.get(nodeId)!;
    }
    // Look in both layouted nodes and full nodes array to find parents
    let node = allLayoutedNodes.find((n) => n.id === nodeId);
    if (!node) {
      node = nodes.find((n) => n.id === nodeId);
    }
    if (!node) {
      // Node doesn't exist anywhere, treat as top-level
      nodeDepths.set(nodeId, 0);
      return 0;
    }
    if (!node.parentId) {
      // Node exists but has no parent
      nodeDepths.set(nodeId, 0);
      return 0;
    }
    const depth = computeDepth(node.parentId) + 1;
    nodeDepths.set(nodeId, depth);
    return depth;
  };

  allLayoutedNodes.forEach((node) => computeDepth(node.id));

  const sortedNodes = allLayoutedNodes.sort((a, b) => {
    const depthA = nodeDepths.get(a.id) ?? 0;
    const depthB = nodeDepths.get(b.id) ?? 0;
    return depthA - depthB;
  });

  const finalNodes = sortedNodes.concat(hiddenNodes);

  return {
    nodes: finalNodes,
    edges,
  };
}

// A comma inside {{ }} or {% %} belongs to the template, as in {{ addresses | join(",") }}.
export function splitEmailList(value: string): Array<string> {
  return (value.match(/(?:\{\{.*?\}\}|\{%.*?%\}|[^,])+/gs) ?? [])
    .map((entry) => entry.trim())
    .filter(Boolean);
}

// Keep this sentinel aligned with skyvern/forge/sdk/workflow/models/parameter.py.
const UNUSED_CUSTOM_SMTP_PLACEHOLDER_AWS_KEY = "UNUSED_CUSTOM_SMTP_PLACEHOLDER";

// Custom SMTP placeholders are undeclared; saving their keys would prevent
// switching back to the platform sender after clearing the custom host.
function declaredSmtpParameterKey(
  parameter: AWSSecretParameter | undefined,
): string | undefined {
  if (
    !parameter ||
    parameter.aws_key === UNUSED_CUSTOM_SMTP_PLACEHOLDER_AWS_KEY
  ) {
    return undefined;
  }
  return parameter.key;
}

// A stored skyvern-1.0 is a pin where the workflow honours chosen engines or a person marked it; elsewhere
// it is the routed Default. `undefined` means the workflow's semantics are unknown, so the engine is kept.
function blockEngineForWorkflow(
  engine: RunEngine | null | undefined,
  effectiveDefaultEngine: RunEngine | null | undefined,
  enginePinned: boolean = false,
): RunEngine | null {
  if (
    engine === RunEngine.SkyvernV1 &&
    !enginePinned &&
    effectiveDefaultEngine === null
  ) {
    return null;
  }
  return engine ?? null;
}

// Only the detail GET computes effective_default_engine; save responses and version listings omit it. It is a
// property of the workflow rather than the version, so the cached detail answers for any version of it.
function workflowEffectiveDefaultEngine(
  workflow: Pick<
    WorkflowApiResponse,
    "workflow_permanent_id" | "effective_default_engine"
  >,
  queryClient: QueryClient,
): RunEngine | null | undefined {
  if ("effective_default_engine" in workflow) {
    return workflow.effective_default_engine;
  }
  return queryClient.getQueryData<WorkflowApiResponse>([
    "workflow",
    workflow.workflow_permanent_id,
  ])?.effective_default_engine;
}

type EngineBearingBlock = {
  engine: RunEngine | null;
  engine_pinned?: boolean;
};

function blockEngineNodeData(
  block: EngineBearingBlock,
  effectiveDefaultEngine: RunEngine | null | undefined,
) {
  return {
    engine: blockEngineForWorkflow(
      block.engine,
      effectiveDefaultEngine,
      block.engine_pinned,
    ),
    enginePinned: block.engine_pinned ?? false,
  };
}

// The marker is written only beside skyvern-1.0, and only when set, so an unmarked block's YAML is unchanged.
function engineYAML(engine: RunEngine | null, enginePinned?: boolean) {
  return {
    engine,
    ...(enginePinned &&
      engine === RunEngine.SkyvernV1 && { engine_pinned: true }),
  };
}

function blockEngineYAML(
  block: EngineBearingBlock,
  effectiveDefaultEngine: RunEngine | null | undefined,
) {
  return engineYAML(
    blockEngineForWorkflow(
      block.engine,
      effectiveDefaultEngine,
      block.engine_pinned,
    ),
    block.engine_pinned,
  );
}

function convertToNode(
  identifiers: { id: string; parentId?: string },
  block: WorkflowBlock,
  editable: boolean,
  effectiveDefaultEngine?: RunEngine | null,
): AppNode {
  const common = {
    draggable: false,
    position: { x: 0, y: 0 },
    connectable: false,
  };
  const commonData: NodeBaseData = {
    debuggable: debuggableWorkflowBlockTypes.has(block.block_type),
    label: block.label,
    continueOnFailure: block.continue_on_failure,
    nextLoopOnFailure: block.next_loop_on_failure,
    editable,
    model: block.model,
    ignoreWorkflowSystemPrompt: block.ignore_workflow_system_prompt ?? false,
    ...docFieldsFromBlock(block),
  };
  switch (block.block_type) {
    case "conditional": {
      const branches =
        block.branch_conditions && block.branch_conditions.length > 0
          ? cloneBranchConditions(block.branch_conditions)
          : createDefaultBranchConditions();
      const defaultBranch =
        branches.find((branch) => branch.is_default) ?? null;
      // Prefer the first branch for initial selection to display the first condition
      const activeBranchId = branches[0]?.id ?? defaultBranch?.id ?? null;
      return {
        ...identifiers,
        ...common,
        type: "conditional",
        data: {
          ...conditionalNodeDefaultData,
          ...commonData,
          branches,
          activeBranchId,
          mergeLabel: block.next_block_label ?? null,
        },
      };
    }
    case "task": {
      return {
        ...identifiers,
        ...common,
        type: "task",
        data: {
          ...commonData,
          url: block.url ?? "",
          navigationGoal: block.navigation_goal ?? "",
          dataExtractionGoal: block.data_extraction_goal ?? "",
          dataSchema:
            block.data_schema == null
              ? "null"
              : typeof block.data_schema === "string"
                ? block.data_schema
                : JSON.stringify(block.data_schema, null, 2),
          errorCodeMapping: JSON.stringify(block.error_code_mapping, null, 2),
          allowDownloads: block.complete_on_download ?? false,
          downloadSuffix: block.download_suffix ?? null,
          maxRetries: block.max_retries ?? null,
          maxStepsOverride: block.max_steps_per_run ?? null,
          parameterKeys: (block.parameters ?? []).map((p) => p.key),
          totpIdentifier: block.totp_identifier ?? null,
          totpVerificationUrl: block.totp_verification_url ?? null,
          disableCache: block.disable_cache ?? false,
          completeCriterion: block.complete_criterion ?? "",
          terminateCriterion: block.terminate_criterion ?? "",
          includeActionHistoryInVerification:
            block.include_action_history_in_verification ?? false,
          completeVerification: block.complete_verification,
          ...blockEngineNodeData(block, effectiveDefaultEngine),
        },
      };
    }
    case "task_v2": {
      // Convert task_v2 blocks to navigation nodes with engine=SkyvernV2
      return {
        ...identifiers,
        ...common,
        type: "navigation",
        data: {
          ...commonData,
          // V2-specific fields
          prompt: block.prompt,
          url: block.url ?? "",
          maxSteps: block.max_steps ?? MAX_STEPS_DEFAULT,
          disableCache: block.disable_cache ?? false,
          totpIdentifier: block.totp_identifier,
          totpVerificationUrl: block.totp_verification_url,
          // Set engine to SkyvernV2 to indicate V2 mode
          engine: RunEngine.SkyvernV2,
          // Default V1 fields (not used in V2 mode but needed for type compatibility)
          navigationGoal: "",
          errorCodeMapping: "null",
          completeCriterion: "",
          terminateCriterion: "",
          maxRetries: null,
          maxStepsOverride: null,
          allowDownloads: false,
          downloadSuffix: null,
          parameterKeys: [],
          includeActionHistoryInVerification: false,
          legacyV2Available: true,
        },
      };
    }
    case "validation": {
      return {
        ...identifiers,
        ...common,
        type: "validation",
        data: {
          ...commonData,
          errorCodeMapping: JSON.stringify(block.error_code_mapping, null, 2),
          completeCriterion: block.complete_criterion ?? "",
          terminateCriterion: block.terminate_criterion ?? "",
          parameterKeys: (block.parameters ?? []).map((p) => p.key),
          disableCache: block.disable_cache ?? false,
          ...blockEngineNodeData(block, effectiveDefaultEngine),
        },
      };
    }
    case "action": {
      return {
        ...identifiers,
        ...common,
        type: "action",
        data: {
          ...commonData,
          url: block.url ?? "",
          navigationGoal: block.navigation_goal ?? "",
          errorCodeMapping: JSON.stringify(block.error_code_mapping, null, 2),
          allowDownloads: block.complete_on_download ?? false,
          downloadSuffix: block.download_suffix ?? null,
          maxRetries: block.max_retries ?? null,
          parameterKeys: (block.parameters ?? []).map((p) => p.key),
          totpIdentifier: block.totp_identifier ?? null,
          totpVerificationUrl: block.totp_verification_url ?? null,
          disableCache: block.disable_cache ?? false,
          selector: block.selector,
          aiFallback: block.ai_fallback,
          ...blockEngineNodeData(block, effectiveDefaultEngine),
        },
      };
    }
    case "navigation": {
      const isV2Engine = block.engine === RunEngine.SkyvernV2;
      return {
        ...identifiers,
        ...common,
        type: "navigation",
        data: {
          ...commonData,
          url: block.url ?? "",
          navigationGoal: block.navigation_goal ?? "",
          errorCodeMapping: JSON.stringify(block.error_code_mapping, null, 2),
          allowDownloads: block.complete_on_download ?? false,
          downloadSuffix: block.download_suffix ?? null,
          maxRetries: block.max_retries ?? null,
          parameterKeys: (block.parameters ?? []).map((p) => p.key),
          totpIdentifier: block.totp_identifier ?? null,
          totpVerificationUrl: block.totp_verification_url ?? null,
          disableCache: block.disable_cache ?? false,
          maxStepsOverride: block.max_steps_per_run ?? null,
          completeCriterion: block.complete_criterion ?? "",
          terminateCriterion: block.terminate_criterion ?? "",
          ...blockEngineNodeData(block, effectiveDefaultEngine),
          completeVerification: block.complete_verification,
          completeCriterionIsUntrusted: block.complete_criterion_is_untrusted,
          legacyV2Available: isV2Engine,
          includeActionHistoryInVerification:
            block.include_action_history_in_verification ?? false,
          // When engine is SkyvernV2, use navigation_goal as the prompt
          prompt: isV2Engine ? (block.navigation_goal ?? "") : "",
          maxSteps: isV2Engine
            ? (block.max_steps_per_run ?? MAX_STEPS_DEFAULT)
            : MAX_STEPS_DEFAULT,
        },
      };
    }
    case "human_interaction": {
      return {
        ...identifiers,
        ...common,
        type: "human_interaction",
        data: {
          ...commonData,
          instructions: block.instructions,
          positiveDescriptor: block.positive_descriptor,
          negativeDescriptor: block.negative_descriptor,
          timeoutSeconds: block.timeout_seconds,
          recipients: block.recipients.join(", "),
          subject: block.subject,
          body: block.body,
          bodyFormat: block.body_format ?? "text",
          sender: block.sender,
        },
      };
    }
    case "extraction": {
      return {
        ...identifiers,
        ...common,
        type: "extraction",
        data: {
          ...commonData,
          url: block.url ?? "",
          dataExtractionGoal: block.data_extraction_goal ?? "",
          dataSchema:
            block.data_schema == null
              ? "null"
              : typeof block.data_schema === "string"
                ? block.data_schema
                : JSON.stringify(block.data_schema, null, 2),
          parameterKeys: (block.parameters ?? []).map((p) => p.key),
          maxRetries: block.max_retries ?? null,
          maxStepsOverride: block.max_steps_per_run ?? null,
          disableCache: block.disable_cache ?? false,
          ...blockEngineNodeData(block, effectiveDefaultEngine),
          exportEnabled: block.export_enabled ?? false,
          exportDataSchema:
            block.export_data_schema == null
              ? extractionExportDataSchemaDefault
              : JSON.stringify(block.export_data_schema, null, 2),
          exportFileName: block.export_file_name ?? "",
          exportRecords: block.export_records ?? "",
        },
      };
    }
    case "login": {
      return {
        ...identifiers,
        ...common,
        type: "login",
        data: {
          ...commonData,
          url: block.url ?? "",
          navigationGoal: block.navigation_goal ?? "",
          errorCodeMapping: JSON.stringify(block.error_code_mapping, null, 2),
          maxRetries: block.max_retries ?? null,
          parameterKeys: (block.parameters ?? []).map((p) => p.key),
          totpIdentifier: block.totp_identifier ?? null,
          totpVerificationUrl: block.totp_verification_url ?? null,
          disableCache: block.disable_cache ?? false,
          maxStepsOverride: block.max_steps_per_run ?? null,
          completeCriterion: block.complete_criterion ?? "",
          terminateCriterion: block.terminate_criterion ?? "",
          includeActionHistoryInVerification:
            block.include_action_history_in_verification ?? false,
          completeVerification: block.complete_verification,
          skipSavedProfile: block.skip_saved_profile,
          ...blockEngineNodeData(block, effectiveDefaultEngine),
        },
      };
    }
    case "wait": {
      return {
        ...identifiers,
        ...common,
        type: "wait",
        data: {
          ...commonData,
          waitInSeconds: String(block.wait_sec ?? 1),
        },
      };
    }
    case "computer_use": {
      return {
        ...identifiers,
        ...common,
        type: "computerUse",
        data: {
          ...commonData,
          navigationGoal: block.navigation_goal,
          maxStepsOverride: block.max_steps_per_run ?? null,
          engine: block.engine,
          maxRetries: block.max_retries ?? null,
          completeCriterion: block.complete_criterion ?? null,
          terminateCriterion: block.terminate_criterion ?? null,
          parameterKeys: (block.parameters ?? []).map((p) => p.key),
        },
      };
    }
    case "terminate": {
      return {
        ...identifiers,
        ...common,
        type: "terminate",
        data: {
          ...commonData,
          reason: block.reason,
          errorCode: block.error_code ?? "",
        },
      };
    }
    case "agent_step": {
      return {
        ...identifiers,
        ...common,
        type: "agentStep",
        data: {
          ...commonData,
          prompt: block.prompt,
          dataSchema: JSON.stringify(block.data_schema, null, 2),
          maxTurns: block.max_turns,
          tools: block.tools ?? [],
          errorCodeMapping: JSON.stringify(
            block.error_code_mapping ?? null,
            null,
            2,
          ),
          approvedDestinations: approvedDestinationsToText(
            block.approved_destinations,
          ),
          allowOpenDestinationsAfterPrivateRead:
            block.allow_open_destinations_after_private_read ?? false,
          parameterKeys: (block.parameters ?? []).map((p) => p.key),
        },
      };
    }
    case "file_download": {
      return {
        ...identifiers,
        ...common,
        type: "fileDownload",
        data: {
          ...commonData,
          url: block.url ?? "",
          navigationGoal: block.navigation_goal ?? "",
          errorCodeMapping: JSON.stringify(block.error_code_mapping, null, 2),
          downloadSuffix: block.download_suffix ?? null,
          maxRetries: block.max_retries ?? null,
          parameterKeys: (block.parameters ?? []).map((p) => p.key),
          totpIdentifier: block.totp_identifier ?? null,
          totpVerificationUrl: block.totp_verification_url ?? null,
          disableCache: block.disable_cache ?? false,
          maxStepsOverride: block.max_steps_per_run ?? null,
          ...blockEngineNodeData(block, effectiveDefaultEngine),
          downloadTimeout: block.download_timeout ?? null, // seconds
          downloadTarget: block.download_target ?? "website",
          path: block.path ?? "{{ workflow_run_id }}",
          prompt: block.prompt ?? null,
          s3Bucket: block.s3_bucket ?? "",
          awsAccessKeyId: block.aws_access_key_id ?? "",
          awsSecretAccessKey: block.aws_secret_access_key ?? "",
          regionName: block.region_name ?? "",
          endpointUrl: block.endpoint_url ?? "",
          azureStorageAccountName: block.azure_storage_account_name ?? "",
          azureStorageAccountKey: block.azure_storage_account_key ?? "",
          azureTenantId: block.azure_tenant_id ?? "",
          azureClientId: block.azure_client_id ?? "",
          azureClientSecret: block.azure_client_secret ?? "",
          azureBlobContainerName: block.azure_blob_container_name ?? "",
          googleCredentialId: block.google_credential_id ?? "",
          googleDriveFolderId: block.google_drive_folder_id ?? "",
          sftpHost: block.sftp_host ?? "",
          sftpPort: block.sftp_port != null ? String(block.sftp_port) : "",
          sftpUsername: block.sftp_username ?? "",
          sftpPassword: block.sftp_password ?? "",
          sftpPrivateKey: block.sftp_private_key ?? "",
          sftpPrivateKeyPassphrase: block.sftp_private_key_passphrase ?? "",
          sftpRemotePath: block.sftp_remote_path ?? "",
          sftpHostKey: block.sftp_host_key ?? "",
          sftpSourcePath: block.sftp_source_path ?? "",
          continueOnEmpty: block.continue_on_empty ?? false,
        },
      };
    }
    case "code": {
      return {
        ...identifiers,
        ...common,
        type: "codeBlock",
        data: {
          ...commonData,
          code: block.code,
          parameterKeys: (block.parameters ?? []).map((p) => p.key),
          errorCodeMapping: JSON.stringify(
            block.error_code_mapping ?? null,
            null,
            2,
          ),
          prompt: block.prompt ?? null,
          steps: block.steps ?? null,
          dataSchema:
            block.data_schema == null
              ? "null"
              : typeof block.data_schema === "string"
                ? block.data_schema
                : JSON.stringify(block.data_schema, null, 2),
          userOwnedGoal: block.user_owned_goal ?? null,
          goalNeedsRegeneration: block.goal_needs_regeneration ?? null,
          codeEditedByHand: block.code_edited_by_hand ?? null,
          totpVerificationUrl: block.totp_verification_url ?? null,
        },
      };
    }
    case "send_email": {
      return {
        ...identifiers,
        ...common,
        type: "sendEmail",
        data: {
          ...commonData,
          body: block.body,
          bodyFormat: block.body_format ?? "text",
          fileAttachments: block.file_attachments.join(", "),
          recipients: block.recipients.join(", "),
          subject: block.subject,
          sender: block.sender,
          smtpHostSecretParameterKey: declaredSmtpParameterKey(block.smtp_host),
          smtpPortSecretParameterKey: declaredSmtpParameterKey(block.smtp_port),
          smtpUsernameSecretParameterKey: declaredSmtpParameterKey(
            block.smtp_username,
          ),
          smtpPasswordSecretParameterKey: declaredSmtpParameterKey(
            block.smtp_password,
          ),
          customSmtpHost: block.custom_smtp_host ?? null,
          customSmtpPort:
            block.custom_smtp_port !== null &&
            block.custom_smtp_port !== undefined
              ? String(block.custom_smtp_port)
              : null,
          customSmtpUsername: block.custom_smtp_username ?? null,
          customSmtpPassword: block.custom_smtp_password ?? null,
          transport: block.transport ?? "smtp",
          credentialId: block.credential_id ?? "",
          credentialSource: block.credential_source ?? "native",
          connectionId: block.connection_id ?? "",
          cc: (block.cc ?? []).join(", "),
          bcc: (block.bcc ?? []).join(", "),
          replyToMessageId: block.reply_to_message_id ?? "",
        },
      };
    }
    case "text_prompt": {
      return {
        ...identifiers,
        ...common,
        type: "textPrompt",
        data: {
          ...commonData,
          prompt: block.prompt,
          jsonSchema: JSON.stringify(block.json_schema, null, 2),
          parameterKeys: (block.parameters ?? []).map((p) => p.key),
        },
      };
    }
    case "data_export": {
      return {
        ...identifiers,
        ...common,
        type: "dataExport",
        data: {
          ...commonData,
          data: block.data,
          dataSchema: JSON.stringify(block.data_schema, null, 2),
          fileName: block.file_name ?? "",
          parameterKeys: (block.parameters ?? []).map((p) => p.key),
        },
      };
    }
    case "for_loop": {
      const loopVariableReference =
        block.loop_variable_reference !== null
          ? block.loop_variable_reference
          : (block.loop_over?.key ?? "");
      return {
        ...identifiers,
        ...common,
        type: "loop",
        data: {
          ...loopNodeDefaultData,
          ...commonData,
          loopKind: "for_each",
          loopValue: block.loop_over?.key ?? "",
          loopVariableReference: loopVariableReference,
          completeIfEmpty: block.complete_if_empty,
          nextLoopOnFailure: block.next_loop_on_failure,
          dataSchema:
            block.data_schema == null
              ? "null"
              : typeof block.data_schema === "string"
                ? block.data_schema
                : JSON.stringify(block.data_schema, null, 2),
        },
      };
    }
    case "while_loop": {
      const wblock = block as WhileLoopBlock;
      const rawExpr = wblock.condition.expression;
      const whileConditionExpression =
        rawExpr.trim() === "" ? "{{ true }}" : rawExpr;
      return {
        ...identifiers,
        ...common,
        type: "loop",
        data: {
          ...loopNodeDefaultData,
          ...commonData,
          loopKind: "while",
          loopValue: "",
          loopVariableReference: "",
          completeIfEmpty: false,
          dataSchema: "null",
          whileConditionExpression,
          whileConditionDescription: wblock.condition.description ?? null,
          whileConditionCriteriaType:
            rawExpr.trim() === ""
              ? inferBranchCriteriaTypeFromExpression(whileConditionExpression)
              : wblock.condition.criteria_type,
        },
      };
    }
    case "file_url_parser": {
      return {
        ...identifiers,
        ...common,
        type: "fileParser",
        data: {
          ...commonData,
          fileUrl: block.file_url,
          fileType: block.file_type ?? "auto_detect",
          jsonSchema: JSON.stringify(block.json_schema, null, 2),
          worksheet: block.worksheet ?? "",
          forceOcr: block.force_ocr ?? false,
          model: block.model,
        },
      };
    }

    case "pdf_parser": {
      return {
        ...identifiers,
        ...common,
        type: "pdfParser",
        data: {
          ...commonData,
          fileUrl: block.file_url,
          jsonSchema: JSON.stringify(block.json_schema, null, 2),
          model: block.model,
        },
      };
    }

    case "download_to_s3": {
      return {
        ...identifiers,
        ...common,
        type: "download",
        data: {
          ...commonData,
          url: block.url,
        },
      };
    }

    case "upload_to_s3": {
      return {
        ...identifiers,
        ...common,
        type: "upload",
        data: {
          ...commonData,
          path: block.path,
        },
      };
    }

    case "file_upload": {
      return {
        ...identifiers,
        ...common,
        type: "fileUpload",
        data: {
          ...commonData,
          path: block.path,
          prompt: block.prompt ?? null,
          storageType: block.storage_type,
          s3Bucket: block.s3_bucket ?? "",
          awsAccessKeyId: block.aws_access_key_id ?? "",
          awsSecretAccessKey: block.aws_secret_access_key ?? "",
          regionName: block.region_name ?? "",
          endpointUrl: block.endpoint_url ?? "",
          azureStorageAccountName: block.azure_storage_account_name ?? "",
          azureStorageAccountKey: block.azure_storage_account_key ?? "",
          azureTenantId: block.azure_tenant_id ?? "",
          azureClientId: block.azure_client_id ?? "",
          azureClientSecret: block.azure_client_secret ?? "",
          azureBlobContainerName: block.azure_blob_container_name ?? "",
          googleCredentialId: block.google_credential_id ?? "",
          googleDriveFolderId: block.google_drive_folder_id ?? "",
          googleDriveSaveAsSheet: block.google_drive_save_as_sheet ?? false,
          sftpHost: block.sftp_host ?? "",
          sftpPort: block.sftp_port != null ? String(block.sftp_port) : "",
          sftpUsername: block.sftp_username ?? "",
          sftpPassword: block.sftp_password ?? "",
          sftpPrivateKey: block.sftp_private_key ?? "",
          sftpPrivateKeyPassphrase: block.sftp_private_key_passphrase ?? "",
          sftpRemotePath: block.sftp_remote_path ?? "",
          sftpHostKey: block.sftp_host_key ?? "",
        },
      };
    }

    case "goto_url": {
      return {
        ...identifiers,
        ...common,
        type: "url",
        data: {
          ...commonData,
          url: block.url,
        },
      };
    }
    case "web_search": {
      return {
        ...identifiers,
        ...common,
        type: "web_search",
        data: {
          ...commonData,
          query: block.query,
          provider: block.provider ?? "auto",
          numResults: block.num_results ?? 10,
          prompt: block.prompt ?? "",
          errorCodeMapping: JSON.stringify(
            foldWebSearchErrorCodeMapping(block),
            null,
            2,
          ),
          jsonSchema: JSON.stringify(block.json_schema ?? null, null, 2),
          parameterKeys: (block.parameters ?? []).map((p) => p.key),
        },
      };
    }
    case "http_request": {
      return {
        ...identifiers,
        ...common,
        type: "http_request",
        data: {
          ...commonData,
          method: block.method,
          url: block.url ?? "",
          headers: JSON.stringify(block.headers || {}, null, 2),
          body: JSON.stringify(block.body || {}, null, 2),
          files: JSON.stringify(block.files || {}, null, 2),
          timeout: block.timeout,
          followRedirects: block.follow_redirects,
          parameterKeys: (block.parameters ?? []).map((p) => p.key),
          downloadFilename: block.download_filename ?? "",
          saveResponseAsFile: block.save_response_as_file ?? false,
          secretResponsePaths: block.secret_response_paths ?? [],
          maxRetries: block.max_retries ?? 0,
          retryDelaySeconds: block.retry_delay_seconds ?? 5,
          retryNonIdempotent: block.retry_non_idempotent ?? false,
        },
      };
    }
    case "print_page": {
      return {
        ...identifiers,
        ...common,
        type: "printPage",
        data: {
          ...commonData,
          captureFormat: block.capture_format ?? "pdf",
          includeTimestamp: block.include_timestamp ?? false,
          customFilename: block.custom_filename ?? "",
          format: block.format ?? "A4",
          landscape: block.landscape ?? false,
          printBackground: block.print_background ?? true,
          parameterKeys: (block.parameters ?? []).map((p) => p.key),
        },
      };
    }
    case "pdf_fill": {
      return {
        ...identifiers,
        ...common,
        type: "pdfFill",
        data: {
          ...commonData,
          fileUrl: block.file_url ?? "",
          prompt: block.prompt ?? "",
          payload:
            typeof block.payload === "string"
              ? block.payload
              : JSON.stringify(block.payload || {}, null, 2),
          llmKey: block.llm_key ?? "",
          parameterKeys: (block.parameters ?? []).map((p) => p.key),
        },
      };
    }
    case "split_pdf": {
      return {
        ...identifiers,
        ...common,
        type: "splitPdf",
        data: {
          ...commonData,
          fileUrl: block.file_url ?? "",
          prompt: block.prompt ?? "",
          llmKey: block.llm_key ?? "",
          parameterKeys: (block.parameters ?? []).map((p) => p.key),
        },
      };
    }
    case "workflow_trigger": {
      return {
        ...identifiers,
        ...common,
        type: "workflowTrigger",
        data: {
          ...commonData,
          workflowPermanentId: block.workflow_permanent_id ?? "",
          workflowTitle: "",
          payload: JSON.stringify(block.payload || {}, null, 2),
          waitForCompletion: block.wait_for_completion ?? true,
          browserSessionId: block.browser_session_id ?? "",
          useParentBrowserSession: block.use_parent_browser_session ?? false,
          parameterKeys: (block.parameters ?? []).map((p) => p.key),
        },
      };
    }
    case "email_inbox": {
      return {
        ...identifiers,
        ...common,
        type: "emailInbox",
        data: {
          ...commonData,
          emailClient: block.email_client ?? "gmail",
          credentialId: block.credential_id ?? "",
          credentialSource: block.credential_source ?? "native",
          connectionId: block.connection_id ?? "",
          folder: block.folder ?? "INBOX",
          prompt: block.prompt ?? "",
          sender: block.sender ?? "",
          subject: block.subject ?? "",
          newerThanDays: block.newer_than_days ?? null,
          maxResults: block.max_results ?? 25,
          includeBody: block.include_body ?? true,
          downloadAttachments: block.download_attachments ?? false,
          messageId: block.message_id ?? "",
          triggerEmail: block.trigger_email ?? false,
          organizeAction: block.organize_action,
          organizeLabel: block.organize_label,
          unreadOnly: block.unread_only ?? false,
          skipLabel: block.skip_label ?? "",
          receivedSinceRunStart: block.received_since_run_start ?? false,
          receivedAfter: block.received_after ?? "",
          maxWaitSeconds: block.max_wait_seconds ?? null,
          skipKnownSenders: block.skip_known_senders ?? false,
          skipSenders: block.skip_senders ?? [],
          checkedLabel: block.checked_label ?? null,
          parameterKeys: (block.parameters ?? []).map((p) => p.key),
        },
      };
    }
    case "google_sheets_read": {
      return {
        ...identifiers,
        ...common,
        type: "googleSheetsRead",
        data: {
          ...commonData,
          spreadsheetUrl: block.spreadsheet_url ?? "",
          sheetName: block.sheet_name ?? "",
          range: block.range ?? "",
          credentialId: block.credential_id ?? "",
          hasHeaderRow: block.has_header_row ?? true,
          parameterKeys: (block.parameters ?? []).map((p) => p.key),
        },
      };
    }
    case "powerbi_query": {
      return {
        ...identifiers,
        ...common,
        type: "powerBIQuery",
        data: {
          ...commonData,
          connectionId: block.connection_id ?? "",
          credentialSource: block.credential_source ?? "native",
          datasetId: block.dataset_id ?? "",
          query: block.query ?? "",
          maxRows: block.max_rows ?? POWERBI_QUERY_DEFAULT_MAX_ROWS,
          parameterKeys: (block.parameters ?? []).map((p) => p.key),
        },
      };
    }
    case "google_sheets_write": {
      return {
        ...identifiers,
        ...common,
        type: "googleSheetsWrite",
        data: {
          ...commonData,
          spreadsheetUrl: block.spreadsheet_url ?? "",
          sheetName: block.sheet_name ?? "",
          range: block.range ?? "",
          credentialId: block.credential_id ?? "",
          writeMode: block.write_mode ?? "append",
          values: block.values ?? "",
          columnMapping: block.column_mapping
            ? JSON.stringify(block.column_mapping, null, 2)
            : "",
          createSheetIfMissing: block.create_sheet_if_missing ?? false,
          parameterKeys: (block.parameters ?? []).map((p) => p.key),
        },
      };
    }
    case "integration_action": {
      return {
        ...identifiers,
        ...common,
        type: "integrationAction",
        data: {
          ...commonData,
          integrationId: block.integration_id,
          actionId: block.action_id,
          connectionId: block.connection_id ?? "",
          inputs: block.inputs ?? {},
          parameterKeys: (block.parameters ?? []).map((p) => p.key),
        },
      };
    }
  }
}

function isTargetlessElse(branch: BranchCondition): boolean {
  return branch.is_default && !branch.next_block_label;
}

function serializeConditionalBlock(
  node: ConditionalNode,
  nodes: Array<AppNode>,
  edges: Array<Edge>,
): ConditionalBlockYAML {
  const mergeLabel = findConditionalMergeLabel(node, nodes, edges) ?? null;
  const mergeIsInferred =
    mergeLabel !== null && mergeLabel === node.data.inferredMergeLabel;

  const branchConditions = node.data.branches.map((branch) => {
    const orderedNodes = getConditionalBranchNodeSequence(
      node.id,
      branch.id,
      nodes,
      edges,
    );
    // A branch that owns no blocks keeps the target it was loaded with when
    // another branch of this same conditional owns that block (for example a
    // shared first block), so the target can never point outside this subtree.
    const loadedTarget =
      branch.next_block_label &&
      nodes.some(
        (n) =>
          isWorkflowBlockNode(n) &&
          n.data.label === branch.next_block_label &&
          n.data.conditionalNodeId === node.id,
      )
        ? branch.next_block_label
        : null;
    const nextBlockLabel =
      orderedNodes[0]?.data.label ??
      loadedTarget ??
      (mergeIsInferred && isTargetlessElse(branch) ? null : mergeLabel);

    return {
      ...branch,
      next_block_label: nextBlockLabel,
      criteria: branch.criteria
        ? {
            ...branch.criteria,
          }
        : null,
    };
  });

  return {
    block_type: "conditional",
    label: node.data.label,
    continue_on_failure: node.data.continueOnFailure,
    next_loop_on_failure: node.data.nextLoopOnFailure ?? false,
    // An inferred merge point is not written back: the backend routes to the
    // conditional's own next_block_label when no branch target applies.
    next_block_label: mergeIsInferred ? null : mergeLabel,
    branch_conditions: branchConditions,
    ...docFieldsFromNodeData(node.data),
  };
}

function generateNodeData(blocks: Array<WorkflowBlock>): Array<{
  id: string;
  previous: string | null;
  next: string | null;
  parentId: string | null;
  block: WorkflowBlock;
}> {
  const idMap = new WeakMap<WorkflowBlock, string>();
  const stack = [...blocks];

  while (stack.length > 0) {
    const block = stack.pop()!;
    const id = nanoid();
    idMap.set(block, id);
    if (isNestedLoopWorkflowBlock(block)) {
      stack.push(...block.loop_blocks);
    }
  }

  return getNodeData(blocks, idMap, null);
}

function getNodeData(
  blocks: Array<WorkflowBlock>,
  ids: WeakMap<WorkflowBlock, string>,
  parentId: string | null,
): Array<{
  id: string;
  previous: string | null;
  next: string | null;
  parentId: string | null;
  block: WorkflowBlock;
}> {
  const data: Array<{
    id: string;
    previous: string | null;
    next: string | null;
    parentId: string | null;
    block: WorkflowBlock;
  }> = [];

  blocks.forEach((block, index) => {
    const id = ids.get(block)!;
    const previous = index === 0 ? null : ids.get(blocks[index - 1]!)!;
    const next =
      index === blocks.length - 1 ? null : ids.get(blocks[index + 1]!)!;
    data.push({ id, previous, next, parentId, block });
    if (isNestedLoopWorkflowBlock(block)) {
      data.push(...getNodeData(block.loop_blocks, ids, id));
    }
  });

  return data;
}

function buildLabelToBlockMap(
  blocks: Array<WorkflowBlock>,
): Map<string, WorkflowBlock> {
  const map = new Map<string, WorkflowBlock>();

  const traverse = (list: Array<WorkflowBlock>) => {
    list.forEach((block) => {
      map.set(block.label, block);
      if (isNestedLoopWorkflowBlock(block)) {
        traverse(block.loop_blocks);
      }
    });
  };

  traverse(blocks);
  return map;
}

export function referencedLabels(blocks: Array<WorkflowBlock>): Set<string> {
  const ref = new Set<string>();
  for (const block of blocks) {
    if (block.next_block_label) {
      ref.add(block.next_block_label);
    }
    if (block.block_type === "conditional") {
      const cond = block as ConditionalBlock;
      for (const branch of cond.branch_conditions) {
        if (branch.next_block_label) {
          ref.add(branch.next_block_label);
        }
      }
    }
  }
  return ref;
}

export function findChainRoot(
  blocks: Array<WorkflowBlock>,
): WorkflowBlock | null {
  if (blocks.length === 0) return null;
  const ref = referencedLabels(blocks);
  const roots = blocks.filter((b) => !ref.has(b.label));
  if (roots.length !== 1) return null;
  return roots[0]!;
}

type LoopChildEntry = {
  id: string;
  block: WorkflowBlock;
};

function orderLoopChildrenByChain(
  childBlocks: Array<WorkflowBlock>,
  byLabel: Map<string, LoopChildEntry>,
): Array<LoopChildEntry> {
  const childLabels = new Set(childBlocks.map((b) => b.label));
  const referenced = new Set<string>();
  for (const block of childBlocks) {
    const next = block.next_block_label;
    if (next && childLabels.has(next)) {
      referenced.add(next);
    }
    if (block.block_type === "conditional") {
      const cond = block as ConditionalBlock;
      for (const branch of cond.branch_conditions) {
        if (
          branch.next_block_label &&
          childLabels.has(branch.next_block_label)
        ) {
          referenced.add(branch.next_block_label);
        }
      }
    }
  }
  const roots = childBlocks.filter((b) => !referenced.has(b.label));
  const result: Array<LoopChildEntry> = [];
  const seen = new Set<string>();
  let cursor: string | undefined =
    roots.length === 1 ? roots[0]!.label : undefined;
  while (cursor && childLabels.has(cursor) && !seen.has(cursor)) {
    seen.add(cursor);
    const entry = byLabel.get(cursor);
    if (entry) result.push(entry);
    const next: string | null | undefined = entry?.block.next_block_label;
    cursor = next && childLabels.has(next) ? next : undefined;
  }
  for (const block of childBlocks) {
    if (!seen.has(block.label)) {
      const entry = byLabel.get(block.label);
      if (entry) result.push(entry);
    }
  }
  return result;
}

export class WorkflowValidationError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "WorkflowValidationError";
  }
}

function validateNestedLoopBlocks(blocks: Array<WorkflowBlock>): void {
  for (const block of blocks) {
    if (isNestedLoopWorkflowBlock(block)) {
      validateWorkflowBlocks(block.loop_blocks, block.label);
    }
  }
}

export function validateWorkflowBlocks(
  blocks: Array<WorkflowBlock>,
  loopLabel: string | null = null,
  finallyBlockLabel: string | null = null,
): void {
  if (blocks.length === 0) return;
  const labelToBlock = new Map<string, WorkflowBlock>();
  const seenLabels = new Set<string>();
  const where = loopLabel ? ` inside loop ${loopLabel}` : "";

  for (const block of blocks) {
    if (seenLabels.has(block.label)) {
      throw new WorkflowValidationError(
        `Duplicate block label detected${where}: ${block.label}`,
      );
    }
    seenLabels.add(block.label);
    // A finally block runs out-of-band, so nothing points at it and it would
    // read as a second root. Mirrors _strip_finally_block_references on the BE.
    if (block.label !== finallyBlockLabel) {
      labelToBlock.set(block.label, block);
    }
  }
  // Only the finally block remained, so there is no graph to check — falling
  // through would report zero roots as a circular reference.
  if (labelToBlock.size === 0) {
    validateNestedLoopBlocks(blocks);
    return;
  }

  const withoutFinally = (target: string | null | undefined) =>
    target === finallyBlockLabel ? null : (target ?? null);
  const graph: MergeGraph = {
    labels: new Set(labelToBlock.keys()),
    branches: new Map(),
  };
  const nextMap = new Map<string, string | null>();
  for (const [label, block] of labelToBlock) {
    nextMap.set(label, withoutFinally(block.next_block_label));
    if (block.block_type === "conditional") {
      graph.branches.set(
        label,
        (block as ConditionalBlock).branch_conditions.map((branch) =>
          withoutFinally(branch.next_block_label),
        ),
      );
    }
  }
  const skippedMergeLink = resolveConditionalMergeEdges(
    [...graph.branches.keys()],
    graph,
    nextMap,
  );

  const adjacency = new Map<string, Set<string>>();
  const incoming = new Map<string, number>();
  for (const label of labelToBlock.keys()) {
    adjacency.set(label, new Set());
    incoming.set(label, 0);
  }

  const addEdge = (source: string, target: string | null | undefined): void => {
    if (!target) return;
    if (!labelToBlock.has(target)) {
      throw new WorkflowValidationError(
        `Block ${source} references unknown next_block_label ${target}${where}`,
      );
    }
    const adj = adjacency.get(source)!;
    if (!adj.has(target)) {
      adj.add(target);
      incoming.set(target, (incoming.get(target) ?? 0) + 1);
    }
  };

  for (const [label, block] of labelToBlock.entries()) {
    const targets = graph.branches.get(label);
    if (!targets) {
      addEdge(label, nextMap.get(label));
      continue;
    }
    targets.forEach((target) => addEdge(label, target));
    // The run falls back to the conditional's own next on an empty branch or a continued failure, which can close a
    // loop that a skipped merge link hid. The runtime's loop-body check leaves this edge out.
    if (
      skippedMergeLink &&
      loopLabel === null &&
      (block.continue_on_failure || targets.some((target) => !target))
    ) {
      addEdge(label, nextMap.get(label));
    }
  }

  const roots: Array<string> = [];
  for (const [label, count] of incoming.entries()) {
    if (count === 0) roots.push(label);
  }
  if (roots.length === 0) {
    throw new WorkflowValidationError(
      `Circular reference detected${where}: every block is the target of another block's next_block_label, so there is no starting block.`,
    );
  }
  if (roots.length > 1) {
    throw new WorkflowValidationError(
      `Disconnected blocks detected${where}: blocks (${roots.sort().join(", ")}) are not reachable from any other block. Every block must be reachable from the first block through next_block_label or conditional branch references.`,
    );
  }

  const queue: Array<string> = [roots[0]!];
  const inDegree = new Map(incoming);
  let visited = 0;
  while (queue.length > 0) {
    const node = queue.shift()!;
    visited += 1;
    for (const neighbor of adjacency.get(node)!) {
      inDegree.set(neighbor, inDegree.get(neighbor)! - 1);
      if (inDegree.get(neighbor) === 0) queue.push(neighbor);
    }
  }
  if (visited !== labelToBlock.size) {
    throw new WorkflowValidationError(
      `Circular reference detected${where}: some blocks form a loop through their next_block_label references, causing an infinite cycle.`,
    );
  }

  validateNestedLoopBlocks(blocks);
}

export function applySequentialDefaulting(
  blocks: Array<WorkflowBlock>,
  finallyBlockLabel: string | null = null,
): Array<WorkflowBlock> {
  if (blocks.length === 0) return blocks;
  const hasConditional = blocks.some((b) => b.block_type === "conditional");
  // Only fill in defaults when the chain cannot already be resolved via
  // adjacency at this level. This mirrors BE validate_loop_blocks
  // (skip_sequential_defaulting=True) for already-explicit chains while still
  // upgrading legacy v1 lists where every next_block_label is null.
  const needsDefaulting = !hasConditional && findChainRoot(blocks) === null;
  // The finally block is never part of the sequential chain: getElements draws
  // its inbound edge as a display-only synthetic edge instead, so defaulting a
  // real edge into it here would materialize that edge on the next save.
  const sequence = blocks.filter(
    (block) => !isBlockFinallyGated(block.label, finallyBlockLabel),
  );
  const nextInSequence = new Map<string, string | null>(
    sequence.map((block, index) => [
      block.label,
      index < sequence.length - 1 ? sequence[index + 1]!.label : null,
    ]),
  );

  return blocks.map((block) => {
    let next = block.next_block_label ?? null;
    if (needsDefaulting && next === null) {
      next = nextInSequence.get(block.label) ?? null;
    }
    if (isNestedLoopWorkflowBlock(block)) {
      return {
        ...block,
        next_block_label: next,
        loop_blocks: applySequentialDefaulting(block.loop_blocks),
      } as WorkflowBlock;
    }
    if (next === (block.next_block_label ?? null)) {
      return block;
    }
    return { ...block, next_block_label: next } as WorkflowBlock;
  });
}

function collectLabelsForBranch(
  startLabel: string | null,
  stopLabel: string | null,
  blocksByLabel: Map<string, WorkflowBlock>,
  finallyBlockLabel: string | null,
  excludeLabels?: Set<string>,
): Array<string> {
  const labels: Array<string> = [];
  const visited = new Set<string>();
  let current = startLabel ?? null;

  while (current && current !== stopLabel && !visited.has(current)) {
    if (isBlockFinallyGated(current, finallyBlockLabel)) {
      break;
    }
    if (excludeLabels?.has(current)) {
      break;
    }
    visited.add(current);
    labels.push(current);
    const block = blocksByLabel.get(current);
    if (!block) {
      break;
    }
    current = block.next_block_label ?? null;
  }

  return labels;
}

// Labels at or before `targetLabel` in execution order: the conditional itself
// plus every block that can reach it via next_block_label / branch references.
// Branch collection excludes these so a back-reference chain cannot pull the
// conditional (or an earlier block) into its own branch (SKY-8216). Computed
// from the graph rather than array position so it is independent of the order
// branch children happen to be serialized in (SKY-10460).
function labelsAtOrBeforeConditional(
  targetLabel: string,
  blocks: Array<WorkflowBlock>,
): Set<string> {
  const present = new Set(blocks.map((block) => block.label));
  const predecessors = new Map<string, Array<string>>();
  const addEdge = (from: string, to: string | null | undefined): void => {
    if (!to || !present.has(to)) {
      return;
    }
    const list = predecessors.get(to) ?? [];
    list.push(from);
    predecessors.set(to, list);
  };
  for (const block of blocks) {
    addEdge(block.label, block.next_block_label);
    if (block.block_type === "conditional") {
      for (const branch of (block as ConditionalBlock).branch_conditions) {
        addEdge(block.label, branch.next_block_label);
      }
    }
  }

  const result = new Set<string>([targetLabel]);
  const queue = [targetLabel];
  while (queue.length > 0) {
    const label = queue.shift()!;
    for (const pred of predecessors.get(label) ?? []) {
      if (!result.has(pred)) {
        result.add(pred);
        queue.push(pred);
      }
    }
  }
  return result;
}

// A conditional with no next_block_label whose branches all converge on one
// block gets that block as its editor merge point, so each branch keeps only
// its own chain instead of the last branch walk claiming the shared tail.
// An Else with no target (including the one the editor adds on open) neither
// blocks convergence nor takes the merge on save.
function inferConditionalMergeLabels(
  blocks: Array<WorkflowBlock>,
  blocksByLabel: Map<string, WorkflowBlock>,
  finallyBlockLabel: string | null,
  inferred: Map<string, string>,
): Array<WorkflowBlock> {
  return blocks.map((block) => {
    if (isNestedLoopWorkflowBlock(block)) {
      return {
        ...block,
        loop_blocks: inferConditionalMergeLabels(
          block.loop_blocks,
          blocksByLabel,
          finallyBlockLabel,
          inferred,
        ),
      } as WorkflowBlock;
    }
    if (block.block_type !== "conditional" || block.next_block_label) {
      return block;
    }
    const excludeLabels = labelsAtOrBeforeConditional(block.label, blocks);
    const chains = block.branch_conditions
      .filter((branch) => !isTargetlessElse(branch))
      .map((branch) =>
        collectLabelsForBranch(
          branch.next_block_label,
          null,
          blocksByLabel,
          finallyBlockLabel,
          excludeLabels,
        ),
      );
    if (chains.length < 2) {
      return block;
    }
    const join = chains[0]!.find((label) =>
      chains.every((chain) => chain.includes(label)),
    );
    if (!join) {
      return block;
    }
    inferred.set(block.label, join);
    const withMerge = { ...block, next_block_label: join };
    blocksByLabel.set(block.label, withMerge);
    return withMerge;
  });
}

/**
 * Reconstructs the proper hierarchical structure for conditional blocks from a flat blocks array.
 * This is the deserialization counterpart to the edge-based serialization logic.
 *
 * Process:
 * 1. Identifies conditional blocks
 * 2. Follows next_block_label chains to determine branch membership
 * 3. Sets parentId and conditional metadata for branch nodes
 * 4. Creates START and NodeAdder nodes for each conditional
 * 5. Creates branch-specific edges based on next_block_label
 */
function reconstructConditionalStructure(
  blocks: Array<WorkflowBlock>,
  nodes: Array<AppNode>,
  labelToNodeMap: Map<string, AppNode>,
  blocksByLabel: Map<string, WorkflowBlock>,
  finallyBlockLabel: string | null,
): { nodes: Array<AppNode>; edges: Array<Edge> } {
  const newNodes = [...nodes];
  const newEdges: Array<Edge> = [];
  const conditionalStartNodeIds = new Map<string, string>();
  const conditionalAdderNodeIds = new Map<string, string>();

  // Initialize all workflow block nodes with null conditional metadata
  newNodes.forEach((node) => {
    if (isWorkflowBlockNode(node)) {
      node.data.conditionalBranchId = node.data.conditionalBranchId ?? null;
      node.data.conditionalLabel = node.data.conditionalLabel ?? null;
      node.data.conditionalNodeId = node.data.conditionalNodeId ?? null;
      node.data.conditionalMergeLabel = node.data.conditionalMergeLabel ?? null;
    }
  });

  // Process each conditional block
  blocks.forEach((block) => {
    if (block.block_type !== "conditional") {
      if (isNestedLoopWorkflowBlock(block)) {
        // Recursively handle conditionals inside loops
        const recursiveResult = reconstructConditionalStructure(
          block.loop_blocks,
          newNodes,
          labelToNodeMap,
          blocksByLabel,
          finallyBlockLabel,
        );
        // Merge edges from recursive call
        newEdges.push(...recursiveResult.edges);
        // Merge nodes from recursive call (deduplicate by id)
        const existingNodeIds = new Set(newNodes.map((n) => n.id));
        recursiveResult.nodes.forEach((node) => {
          if (!existingNodeIds.has(node.id)) {
            newNodes.push(node);
            existingNodeIds.add(node.id);
          }
        });
      }
      return;
    }

    const conditionalNode = labelToNodeMap.get(block.label);
    if (!conditionalNode) {
      return;
    }

    const excludeLabels = labelsAtOrBeforeConditional(block.label, blocks);

    // Create START and NodeAdder nodes for this conditional
    const startNodeId = nanoid();
    const adderNodeId = nanoid();

    newNodes.push(
      startNode(
        startNodeId,
        {
          withWorkflowSettings: false,
          editable: true,
          label: "__start_block__",
          parentNodeType: "conditional",
        },
        conditionalNode.id,
      ),
    );

    newNodes.push(nodeAdderNode(adderNodeId, conditionalNode.id));

    conditionalStartNodeIds.set(conditionalNode.id, startNodeId);
    conditionalAdderNodeIds.set(conditionalNode.id, adderNodeId);

    // Process each branch
    block.branch_conditions.forEach((branch) => {
      // Collect all block labels in this branch by following next_block_label chain
      const labels = collectLabelsForBranch(
        branch.next_block_label,
        block.next_block_label ?? null,
        blocksByLabel,
        finallyBlockLabel,
        excludeLabels,
      );

      // Set metadata and parentId for all nodes in this branch
      labels.forEach((label) => {
        const targetNode = labelToNodeMap.get(label);
        if (targetNode && isWorkflowBlockNode(targetNode)) {
          targetNode.data = {
            ...targetNode.data,
            conditionalBranchId: branch.id,
            conditionalLabel: block.label,
            conditionalNodeId: conditionalNode.id,
            conditionalMergeLabel: block.next_block_label ?? null,
            loadedNextLabel: blocksByLabel.get(label)?.next_block_label ?? null,
            loadedBranchKey: branchKey(conditionalNode.id, branch.id),
          };
          targetNode.parentId = conditionalNode.id;
        }
      });

      // Create edges for this branch
      if (labels.length === 0) {
        // Empty branch: START → NodeAdder
        newEdges.push({
          id: nanoid(),
          type: "default",
          source: startNodeId,
          target: adderNodeId,
          style: { strokeWidth: 2 },
          data: {
            conditionalNodeId: conditionalNode.id,
            conditionalBranchId: branch.id,
          },
        });
      } else {
        // Branch with blocks
        const branchNodeIds = labels
          .map((label) => labelToNodeMap.get(label)?.id)
          .filter(Boolean) as string[];

        // START → first block
        if (branchNodeIds[0]) {
          newEdges.push({
            id: nanoid(),
            type: "edgeWithAddButton",
            source: startNodeId,
            target: branchNodeIds[0],
            style: { strokeWidth: 2 },
            data: {
              conditionalNodeId: conditionalNode.id,
              conditionalBranchId: branch.id,
            },
          });
        }

        // Chain blocks together based on next_block_label
        for (let i = 0; i < labels.length - 1; i++) {
          const currentLabel = labels[i];
          const nextLabel = labels[i + 1];
          const currentNodeId = labelToNodeMap.get(currentLabel!)?.id;
          const nextNodeId = labelToNodeMap.get(nextLabel!)?.id;

          if (currentNodeId && nextNodeId) {
            newEdges.push({
              id: nanoid(),
              type: "edgeWithAddButton",
              source: currentNodeId,
              target: nextNodeId,
              style: { strokeWidth: 2 },
              data: {
                conditionalNodeId: conditionalNode.id,
                conditionalBranchId: branch.id,
              },
            });
          }
        }

        // Last block → NodeAdder
        const lastNodeId = branchNodeIds[branchNodeIds.length - 1];
        if (lastNodeId) {
          newEdges.push({
            id: nanoid(),
            type: "default",
            source: lastNodeId,
            target: adderNodeId,
            style: { strokeWidth: 2 },
            data: {
              conditionalNodeId: conditionalNode.id,
              conditionalBranchId: branch.id,
            },
          });
        }
      }
    });
  });

  return { nodes: newNodes, edges: newEdges };
}

export function getConditionalBranchNodeSequence(
  conditionalNodeId: string,
  branchId: string,
  nodes: Array<AppNode>,
  edges: Array<Edge>,
): Array<WorkflowBlockNode> {
  const branchNodes = nodes.filter(
    (node): node is WorkflowBlockNode =>
      isWorkflowBlockNode(node) &&
      node.data.conditionalNodeId === conditionalNodeId &&
      node.data.conditionalBranchId === branchId,
  );

  if (branchNodes.length === 0) {
    return [];
  }

  const nodeById = new Map(branchNodes.map((node) => [node.id, node]));
  const branchNodeIds = new Set(nodeById.keys());

  const heads = branchNodes.filter((node) => {
    const incoming = edges.filter((edge) => edge.target === node.id);
    return !incoming.some((edge) => branchNodeIds.has(edge.source));
  });

  const startNode = heads[0] ?? branchNodes[0]!;
  const ordered: Array<WorkflowBlockNode> = [];
  const visited = new Set<string>();
  let current: WorkflowBlockNode | undefined = startNode;

  while (current && !visited.has(current.id)) {
    ordered.push(current);
    visited.add(current.id);
    const nextEdge = edges.find((edge) => edge.source === current!.id);
    if (!nextEdge || !branchNodeIds.has(nextEdge.target)) {
      break;
    }
    current = nodeById.get(nextEdge.target);
  }

  return ordered;
}

function getConditionalBranchNodeIds(
  conditionalNodeId: string,
  nodes: Array<AppNode>,
): Set<string> {
  return new Set(
    nodes
      .filter(
        (node) =>
          isWorkflowBlockNode(node) &&
          // Do NOT filter by !node.hidden here. Hidden is a UI-only concept
          // for branch tab visibility. Serialization must consider all branch
          // nodes to correctly identify merge targets.
          node.data.conditionalNodeId === conditionalNodeId &&
          Boolean(node.data.conditionalBranchId),
      )
      .map((node) => node.id),
  );
}

function findConditionalMergeTargetId(
  conditionalNodeId: string,
  nodes: Array<AppNode>,
  edges: Array<Edge>,
): string | null {
  const branchNodeIds = getConditionalBranchNodeIds(conditionalNodeId, nodes);
  const visited = new Set<string>();
  let currentSource = conditionalNodeId;
  const maxIterations = 1000;
  let iterations = 0;
  // Use ALL edges when finding merge target, not just visible ones
  // We need to consider all branches when serializing
  const allEdges = edges;

  while (iterations < maxIterations) {
    iterations++;
    const nextEdge = allEdges.find(
      (edge) => edge.source === currentSource && !isSyntheticEdge(edge),
    );
    if (!nextEdge) {
      return null;
    }
    if (visited.has(nextEdge.target)) {
      return null;
    }
    visited.add(nextEdge.target);
    if (branchNodeIds.has(nextEdge.target)) {
      currentSource = nextEdge.target;
      continue;
    }
    const targetNode = nodes.find((node) => node.id === nextEdge.target);
    // Don't filter by hidden when serializing - we need all nodes
    if (!targetNode) {
      return null;
    }
    if (targetNode.type === "nodeAdder" || targetNode.type === "start") {
      currentSource = targetNode.id;
      continue;
    }
    return targetNode.id;
  }

  return null;
}

function findConditionalMergeLabel(
  conditionalNode: ConditionalNode,
  nodes: Array<AppNode>,
  edges: Array<Edge>,
): string | null {
  const mergeTargetId = findConditionalMergeTargetId(
    conditionalNode.id,
    nodes,
    edges,
  );
  if (!mergeTargetId) {
    // A conditional ending an enclosing branch keeps its loaded merge when
    // that is where the enclosing branch continues.
    const parentId = conditionalNode.data.conditionalNodeId;
    const loadedMerge = conditionalNode.data.mergeLabel;
    return loadedMerge &&
      parentId &&
      findNextBlockLabel(parentId, nodes, edges) === loadedMerge
      ? loadedMerge
      : null;
  }
  const targetNode = nodes.find(
    (node) => node.id === mergeTargetId && isWorkflowBlockNode(node),
  ) as WorkflowBlockNode | undefined;
  return targetNode?.data.label ?? null;
}

export function defaultEdge(source: string, target: string): Edge {
  return {
    id: nanoid(),
    type: "default",
    source,
    target,
    style: {
      strokeWidth: 2,
    },
  } as Edge;
}

export function edgeWithAddButton(source: string, target: string): Edge {
  return {
    id: nanoid(),
    type: "edgeWithAddButton",
    source,
    target,
    style: {
      strokeWidth: 2,
    },
    zIndex: REACT_FLOW_EDGE_Z_INDEX,
  } as Edge;
}

// Display-only edges: rendered like any chain edge but never serialized into a
// real next_block_label. Currently only the finally-block chaining edge.
export function isSyntheticEdge(edge: Edge): boolean {
  return (edge.data as { synthetic?: boolean } | undefined)?.synthetic === true;
}

export function startNode(
  id: string,
  data: StartNodeData,
  parentId?: string,
): StartNode {
  const node: StartNode = {
    id,
    type: "start",
    position: { x: 0, y: 0 },
    data,
    draggable: false,
    connectable: false,
  };
  if (parentId) {
    node.parentId = parentId;
  }
  return node;
}

export function nodeAdderNode(id: string, parentId?: string): NodeAdderNode {
  const node: NodeAdderNode = {
    id,
    type: "nodeAdder",
    position: { x: 0, y: 0 },
    data: {},
    draggable: false,
    connectable: false,
  };
  if (parentId) {
    node.parentId = parentId;
  }
  return node;
}

function getElements(
  blocks: Array<WorkflowBlock>,
  settings: WorkflowSettings,
  editable: boolean,
  effectiveDefaultEngine?: RunEngine | null,
  options?: { emailProviderCatalog?: IntegrationCatalogEntryWithActions[] },
): {
  nodes: Array<AppNode>;
  edges: Array<Edge>;
  validationError: WorkflowValidationError | null;
} {
  blocks = applySequentialDefaulting(
    blocks,
    settings.finallyBlockLabel ?? null,
  );

  // In editor / debugger contexts, surface the same shape errors the backend
  // raises at execute-time. Comparison/visualization views (editable=false)
  // intentionally stay permissive to render historical snapshots. We catch
  // here (instead of letting it propagate to the route error boundary) so
  // workflows saved before the validator landed still render — callers can
  // surface `validationError` as a banner and let users repair in-UI.
  let validationError: WorkflowValidationError | null = null;
  if (editable) {
    try {
      validateWorkflowBlocks(blocks, null, settings.finallyBlockLabel ?? null);
    } catch (err) {
      if (err instanceof WorkflowValidationError) {
        validationError = err;
      } else {
        throw err;
      }
    }
  }

  const inferredMergeLabels = new Map<string, string>();
  // An outer conditional's branches only reach the shared join once a nested
  // conditional's own merge is inferred, so repeat until nothing new is found.
  for (let found = -1; found !== inferredMergeLabels.size; ) {
    found = inferredMergeLabels.size;
    blocks = inferConditionalMergeLabels(
      blocks,
      buildLabelToBlockMap(blocks),
      settings.finallyBlockLabel ?? null,
      inferredMergeLabels,
    );
  }

  const data = generateNodeData(blocks);
  const nodes: Array<AppNode> = [];
  const edges: Array<Edge> = [];
  const blocksByLabel = buildLabelToBlockMap(blocks);
  // The finally block runs out-of-band, so it never competes as the chain root
  // unless it is the only block in the workflow.
  const nonFinallyBlocks = blocks.filter(
    (block) =>
      !isBlockFinallyGated(block.label, settings.finallyBlockLabel ?? null),
  );
  const blocksForRootDiscovery =
    nonFinallyBlocks.length > 0 ? nonFinallyBlocks : blocks;

  const startNodeId = nanoid();
  nodes.push(
    startNode(startNodeId, {
      withWorkflowSettings: true,
      totpVerificationUrl: settings.totpVerificationUrl,
      totpIdentifier: settings.totpIdentifier,
      adaptiveCaching: settings.adaptiveCaching,
      generateScriptOnTerminal: settings.generateScriptOnTerminal,
      persistBrowserSession: settings.persistBrowserSession,
      reuseBrowserSession: settings.reuseBrowserSession,
      pinSavedSessionIp: settings.pinSavedSessionIp,
      browserProfileId: settings.browserProfileId,
      browserProfileKey: settings.browserProfileKey,
      proxyLocation: settings.proxyLocation,
      webhookCallbackUrl: settings.webhookCallbackUrl ?? "",
      model: settings.model,
      maxScreenshotScrolls: settings.maxScreenshotScrolls,
      maxElapsedTimeMinutes: settings.maxElapsedTimeMinutes ?? null,
      extraHttpHeaders: settings.extraHttpHeaders,
      cdpConnectHeaders: settings.cdpConnectHeaders,
      editable,
      runWith: settings.runWith,
      browserType: settings.browserType ?? null,
      codeVersion: settings.codeVersion,
      scriptCacheKey: settings.scriptCacheKey,
      aiFallback: settings.aiFallback ?? true,
      maskSecrets: settings.maskSecrets,
      label: "__start_block__",
      runSequentially: settings.runSequentially,
      sequentialKey: settings.sequentialKey,
      finallyBlockLabel: settings.finallyBlockLabel ?? null,
      workflowSystemPrompt: settings.workflowSystemPrompt ?? null,
      errorCodeMapping: settings.errorCodeMapping ?? null,
      retryPolicy: normalizeRetryPolicy(settings.retryPolicy),
    }),
  );

  const labelToNode = new Map<string, AppNode>();

  // Create all nodes first (without edges)
  data.forEach((d) => {
    const node = convertToNode(
      {
        id: d.id,
        parentId: d.parentId ?? undefined,
      },
      d.block,
      editable,
      effectiveDefaultEngine,
    );
    if (isConditionalNode(node)) {
      node.data.inferredMergeLabel =
        inferredMergeLabels.get(node.data.label) ?? null;
    }
    nodes.push(node);
    if (isWorkflowBlockNode(node)) {
      labelToNode.set(node.data.label, node);
    }
  });

  const loopBlocks = data.filter(
    (d): d is typeof d & { block: ForLoopBlock | WhileLoopBlock } =>
      isNestedLoopWorkflowBlock(d.block),
  );
  loopBlocks.forEach((block) => {
    const loopBlock = block.block;
    const startNodeId = nanoid();
    nodes.push(
      startNode(
        startNodeId,
        {
          withWorkflowSettings: false,
          editable,
          label: "__start_block__",
        },
        block.id,
      ),
    );

    // Collect labels that belong to conditional branches inside this loop so we
    // don't chain them as top-level loop children (they are handled by the
    // conditional's own edges).
    const branchLabels = new Set<string>();
    const collectBranchLabels = (loopChildren: Array<WorkflowBlock>) => {
      loopChildren.forEach((child) => {
        if (child.block_type === "conditional") {
          const loopExclude = labelsAtOrBeforeConditional(
            child.label,
            loopChildren,
          );
          child.branch_conditions.forEach((branch) => {
            collectLabelsForBranch(
              branch.next_block_label,
              child.next_block_label ?? null,
              blocksByLabel,
              settings.finallyBlockLabel ?? null,
              loopExclude,
            ).forEach((label) => branchLabels.add(label));
          });
        }
        if (isNestedLoopWorkflowBlock(child)) {
          collectBranchLabels(child.loop_blocks);
        }
      });
    };
    collectBranchLabels(loopBlock.loop_blocks);

    // Only keep loop children that are not part of any conditional branch.
    const children = data.filter(
      (b) => b.parentId === block.id && !branchLabels.has(b.block.label),
    );
    const adderNodeId = nanoid();

    if (children.length === 0) {
      edges.push(defaultEdge(startNodeId, adderNodeId));
      nodes.push(nodeAdderNode(adderNodeId, block.id));
      return;
    }

    // Chain children by walking next_block_label from the in-degree-zero
    // child rather than by array order. Same Approach B logic as the
    // top-level loader - see findChainRoot.
    const childBlocks = children.map((c) => c.block);
    const childByLabel = new Map(children.map((c) => [c.block.label, c]));
    const orderedChildren = orderLoopChildrenByChain(childBlocks, childByLabel);

    edges.push(edgeWithAddButton(startNodeId, orderedChildren[0]!.id));
    for (let i = 0; i < orderedChildren.length - 1; i++) {
      edges.push(
        edgeWithAddButton(orderedChildren[i]!.id, orderedChildren[i + 1]!.id),
      );
    }

    const lastChild = orderedChildren[orderedChildren.length - 1]!;
    nodes.push(nodeAdderNode(adderNodeId, block.id));
    edges.push(defaultEdge(lastChild.id, adderNodeId));
  });

  // Reconstruct conditional hierarchy and create conditional edges
  const conditionalResult = reconstructConditionalStructure(
    blocks,
    nodes,
    labelToNode,
    blocksByLabel,
    settings.finallyBlockLabel ?? null,
  );
  nodes.length = 0;
  nodes.push(...conditionalResult.nodes);
  edges.push(...conditionalResult.edges);

  // Create top-level edges based on next_block_label (not array order!)
  // We'll filter out conditional branch blocks below by checking conditionalNodeId
  //
  // Detect cycles by walking the next_block_label chain (not array order, since the
  // two can differ). React Flow crashes when rendering cyclic edge graphs.
  const cycleBackEdgeLabels = new Set<string>();
  {
    const visited = new Set<string>();
    const chainRoot = findChainRoot(blocksForRootDiscovery);
    let current = chainRoot?.label ?? null;
    while (current && !visited.has(current)) {
      visited.add(current);
      const block = blocksByLabel.get(current);
      if (!block) break;
      const next = block.next_block_label ?? null;
      if (next && visited.has(next)) {
        // This block's next_block_label closes a cycle — mark it
        cycleBackEdgeLabels.add(current);
        break;
      }
      current = next;
    }
  }

  blocks.forEach((block) => {
    const sourceNode = labelToNode.get(block.label);
    if (!sourceNode || !isWorkflowBlockNode(sourceNode)) {
      return;
    }

    // Skip if this block is inside a conditional branch (edges already created above)
    if (sourceNode.data.conditionalNodeId) {
      return;
    }

    // Find target block using next_block_label
    const nextLabel = block.next_block_label;
    if (nextLabel) {
      // Skip edges that close a cycle in the next_block_label chain
      if (cycleBackEdgeLabels.has(block.label)) {
        return;
      }
      const targetNode = labelToNode.get(nextLabel);
      if (targetNode) {
        edges.push(edgeWithAddButton(sourceNode.id, targetNode.id));
      }
    }
  });

  // Connect workflow START to the chain root (computed via adjacency, not
  // array order - see findChainRoot / Approach B in SKY-9051 design doc).
  if (blocks.length > 0) {
    const chainRoot = findChainRoot(blocksForRootDiscovery);
    const rootNode = chainRoot ? labelToNode.get(chainRoot.label) : null;
    if (rootNode) {
      edges.push(edgeWithAddButton(startNodeId, rootNode.id));
    }
  }

  // Create final NodeAdder at the end of the workflow
  const adderNodeId = nanoid();
  nodes.push(nodeAdderNode(adderNodeId));

  if (blocks.length === 0) {
    edges.push(defaultEdge(startNodeId, adderNodeId));
  } else {
    // Find a top-level terminal block: one whose next_block_label is null OR
    // whose chain edge was skipped as a cycle break, and not inside a
    // conditional branch. Position in blocks[] is irrelevant.
    const lastBlock = blocksForRootDiscovery.find((block) => {
      if (
        block.next_block_label !== null &&
        !cycleBackEdgeLabels.has(block.label)
      ) {
        return false;
      }
      const node = labelToNode.get(block.label);
      return node && isWorkflowBlockNode(node) && !node.data.conditionalNodeId;
    });
    const lastNode = lastBlock ? labelToNode.get(lastBlock.label) : undefined;

    // The finally block always renders last in the main chain. When no real
    // edge reaches it, chain the main-chain tail into it with a synthetic
    // edge so it never renders detached; `synthetic` keeps it out of
    // serialization (findNextBlockLabel), so saves stay byte-equivalent.
    const finallyNodeId = findFinallyBlockNodeId(
      nodes,
      settings.finallyBlockLabel ?? null,
    );
    const finallyHasRealInboundEdge = finallyNodeId
      ? edges.some((edge) => edge.target === finallyNodeId)
      : false;
    if (finallyNodeId && !finallyHasRealInboundEdge && lastNode) {
      const syntheticEdge = edgeWithAddButton(lastNode.id, finallyNodeId);
      syntheticEdge.data = { ...syntheticEdge.data, synthetic: true };
      edges.push(syntheticEdge);
    }

    const chainTailNodeId = finallyNodeId ?? lastNode?.id;
    if (chainTailNodeId) {
      edges.push(defaultEdge(chainTailNodeId, adderNodeId));
    }
  }

  // Determine the initial active branch for each conditional node.
  // Walk the nodes array (not blocks) so nested conditionals inside
  // loops or other conditionals are included.
  const conditionalNodeToActiveBranch = new Map<string, string>();
  nodes.forEach((node) => {
    if (!isConditionalNode(node)) {
      return;
    }
    const activeBranch = node.data.activeBranchId;
    if (activeBranch) {
      conditionalNodeToActiveBranch.set(node.id, activeBranch);
    }
  });

  // Hide branch nodes that are not part of the active branch
  nodes.forEach((node) => {
    if (!isWorkflowBlockNode(node)) {
      return;
    }
    const conditionalNodeId = node.data.conditionalNodeId;
    const branchId = node.data.conditionalBranchId;
    if (!conditionalNodeId || !branchId) {
      return;
    }

    const activeBranchId = conditionalNodeToActiveBranch.get(conditionalNodeId);
    node.hidden = Boolean(
      activeBranchId && branchId !== activeBranchId && branchId !== null,
    );
  });

  // Cascade visibility to descendants (for nested conditionals)
  // Collect all nodes that had their visibility set
  const nodesWithVisibilitySet = nodes.filter(
    (node) =>
      isWorkflowBlockNode(node) &&
      node.data.conditionalNodeId &&
      node.data.conditionalBranchId,
  );

  nodesWithVisibilitySet.forEach((node) => {
    if (node.hidden) {
      // Cascade hide to all descendants
      const allNodes = updateNodeAndDescendantsVisibility(nodes, node.id, true);
      // Update nodes array with cascaded visibility
      allNodes.forEach((updatedNode) => {
        const index = nodes.findIndex((n) => n.id === updatedNode.id);
        if (index !== -1) {
          nodes[index] = updatedNode;
        }
      });
    }
  });

  const hiddenNodeIds = new Set(
    nodes.filter((node) => node.hidden).map((node) => node.id),
  );

  edges.forEach((edge) => {
    const edgeData = edge.data as ConditionalEdgeData | undefined;
    const conditionalNodeId = edgeData?.conditionalNodeId;
    const conditionalBranchId = edgeData?.conditionalBranchId;
    const activeBranchId = conditionalNodeId
      ? conditionalNodeToActiveBranch.get(conditionalNodeId)
      : null;
    const branchHidden =
      Boolean(
        conditionalNodeId &&
        conditionalBranchId &&
        activeBranchId &&
        conditionalBranchId !== activeBranchId,
      ) ?? false;

    const nodeHidden =
      hiddenNodeIds.has(edge.source) || hiddenNodeIds.has(edge.target);

    edge.hidden = branchHidden || nodeHidden;
  });

  return {
    nodes: options?.emailProviderCatalog
      ? nodes.map((node) =>
          providerBlockFromStoredEmail(node, options.emailProviderCatalog),
        )
      : nodes,
    edges,
    validationError,
  };
}

function createNode(
  identifiers: { id: string; parentId?: string },
  nodeType: NonNullable<WorkflowBlockNode["type"]>,
  label: string,
): WorkflowBlockNode {
  const common = {
    draggable: false,
    position: { x: 0, y: 0 },
  };
  switch (nodeType) {
    case "task": {
      return {
        ...identifiers,
        ...common,
        type: "task",
        data: {
          ...taskNodeDefaultData,
          label,
        },
      };
    }
    case "taskv2": {
      // Defensive fallback for stale callers that still request the removed
      // add-menu type. Persisted task_v2 blocks are preserved by blockToNode.
      return {
        ...identifiers,
        ...common,
        type: "navigation",
        data: {
          ...navigationNodeDefaultData,
          label,
        },
      };
    }
    case "validation": {
      return {
        ...identifiers,
        ...common,
        type: "validation",
        data: {
          ...validationNodeDefaultData,
          label,
        },
      };
    }
    case "human_interaction": {
      return {
        ...identifiers,
        ...common,
        type: "human_interaction",
        data: {
          ...humanInteractionNodeDefaultData,
          label,
        },
      };
    }
    case "action": {
      return {
        ...identifiers,
        ...common,
        type: "action",
        data: {
          ...actionNodeDefaultData,
          label,
        },
      };
    }
    case "navigation": {
      return {
        ...identifiers,
        ...common,
        type: "navigation",
        data: {
          ...navigationNodeDefaultData,
          label,
        },
      };
    }
    case "extraction": {
      return {
        ...identifiers,
        ...common,
        type: "extraction",
        data: {
          ...extractionNodeDefaultData,
          label,
        },
      };
    }
    case "login": {
      return {
        ...identifiers,
        ...common,
        type: "login",
        data: {
          ...loginNodeDefaultData,
          label,
        },
      };
    }
    case "wait": {
      return {
        ...identifiers,
        ...common,
        type: "wait",
        data: {
          ...waitNodeDefaultData,
          label,
        },
      };
    }
    case "computerUse": {
      return {
        ...identifiers,
        ...common,
        type: "computerUse",
        data: {
          ...computerUseNodeDefaultData,
          label,
        },
      };
    }
    case "terminate": {
      return {
        ...identifiers,
        ...common,
        type: "terminate",
        data: {
          ...terminateNodeDefaultData,
          label,
        },
      };
    }
    case "agentStep": {
      return {
        ...identifiers,
        ...common,
        type: "agentStep",
        data: {
          ...agentStepNodeDefaultData,
          label,
        },
      };
    }
    case "fileDownload": {
      return {
        ...identifiers,
        ...common,
        type: "fileDownload",
        data: {
          ...fileDownloadNodeDefaultData,
          label,
        },
      };
    }
    case "loop": {
      return {
        ...identifiers,
        ...common,
        type: "loop",
        data: {
          ...loopNodeDefaultData,
          label,
        },
      };
    }
    case "codeBlock": {
      return {
        ...identifiers,
        ...common,
        type: "codeBlock",
        data: {
          ...codeBlockNodeDefaultData,
          label,
        },
      };
    }
    case "dataExport": {
      return {
        ...identifiers,
        ...common,
        type: "dataExport",
        data: {
          ...dataExportNodeDefaultData,
          label,
        },
      };
    }
    case "download": {
      return {
        ...identifiers,
        ...common,
        type: "download",
        data: {
          ...downloadNodeDefaultData,
          label,
        },
      };
    }
    case "upload": {
      return {
        ...identifiers,
        ...common,
        type: "upload",
        data: {
          ...uploadNodeDefaultData,
          label,
        },
      };
    }
    case "sendEmail": {
      return {
        ...identifiers,
        ...common,
        type: "sendEmail",
        data: {
          ...sendEmailNodeDefaultData,
          label,
        },
      };
    }
    case "textPrompt": {
      return {
        ...identifiers,
        ...common,
        type: "textPrompt",
        data: {
          ...textPromptNodeDefaultData,
          label,
        },
      };
    }
    case "fileParser": {
      return {
        ...identifiers,
        ...common,
        type: "fileParser",
        data: {
          ...fileParserNodeDefaultData,
          label,
        },
      };
    }
    case "pdfParser": {
      return {
        ...identifiers,
        ...common,
        type: "pdfParser",
        data: {
          ...pdfParserNodeDefaultData,
          label,
        },
      };
    }
    case "url": {
      return {
        ...identifiers,
        ...common,
        type: "url",
        data: {
          ...urlNodeDefaultData,
          label,
        },
      };
    }
    case "fileUpload": {
      return {
        ...identifiers,
        ...common,
        type: "fileUpload",
        data: {
          ...fileUploadNodeDefaultData,
          label,
        },
      };
    }
    case "web_search": {
      return {
        ...identifiers,
        ...common,
        type: "web_search",
        data: {
          ...webSearchNodeDefaultData,
          label,
        },
      };
    }
    case "http_request": {
      return {
        ...identifiers,
        ...common,
        type: "http_request",
        data: {
          ...httpRequestNodeDefaultData,
          label,
        },
      };
    }
    case "printPage": {
      return {
        ...identifiers,
        ...common,
        type: "printPage",
        data: {
          ...printPageNodeDefaultData,
          label,
        },
      };
    }
    case "pdfFill": {
      return {
        ...identifiers,
        ...common,
        type: "pdfFill",
        data: {
          ...pdfFillNodeDefaultData,
          label,
        },
      };
    }
    case "splitPdf": {
      return {
        ...identifiers,
        ...common,
        type: "splitPdf",
        data: {
          ...splitPdfNodeDefaultData,
          label,
        },
      };
    }
    case "workflowTrigger": {
      return {
        ...identifiers,
        ...common,
        type: "workflowTrigger",
        data: {
          ...workflowTriggerNodeDefaultData,
          label,
        },
      };
    }
    case "emailInbox": {
      return {
        ...identifiers,
        ...common,
        type: "emailInbox",
        data: {
          ...emailInboxNodeDefaultData,
          label,
        },
      };
    }
    case "googleSheetsRead": {
      return {
        ...identifiers,
        ...common,
        type: "googleSheetsRead",
        data: {
          ...googleSheetsReadNodeDefaultData,
          label,
        },
      };
    }
    case "powerBIQuery": {
      return {
        ...identifiers,
        ...common,
        type: "powerBIQuery",
        data: {
          ...powerBIQueryNodeDefaultData,
          label,
        },
      };
    }
    case "googleSheetsWrite": {
      return {
        ...identifiers,
        ...common,
        type: "googleSheetsWrite",
        data: {
          ...googleSheetsWriteNodeDefaultData,
          label,
        },
      };
    }
    case "integrationAction": {
      return {
        ...identifiers,
        ...common,
        type: "integrationAction",
        data: {
          ...integrationActionNodeDefaultData,
          label,
        },
      };
    }
    case "conditional": {
      const branches = createDefaultBranchConditions();
      return {
        ...identifiers,
        ...common,
        type: "conditional",
        data: {
          ...conditionalNodeDefaultData,
          label,
          branches,
          activeBranchId: branches[0]?.id ?? null,
        },
      };
    }
  }
}

function JSONParseSafe(json: string): Record<string, unknown> | null {
  try {
    return JSON.parse(json);
  } catch {
    return null;
  }
}

function JSONSafeOrString(
  json: string,
): Record<string, unknown> | string | null {
  if (!json) {
    return null;
  }
  try {
    return JSON.parse(json);
  } catch {
    return json;
  }
}

function JSONSafeOrStringAllowArrays(
  json: string,
): Record<string, unknown> | Array<unknown> | string | null {
  if (!json) {
    return null;
  }
  try {
    return JSON.parse(json);
  } catch {
    return json;
  }
}

function serializeLoopNodeToYAML(
  node: LoopNode,
  loopChildren: Array<BlockYAML>,
  nextBlockLabel: string | null,
): ForLoopBlockYAML | WhileLoopBlockYAML {
  const loopKind = node.data.loopKind;
  if (loopKind === "while") {
    return serializeLoopNodeWhileBranchToYAML(
      node,
      loopChildren,
      nextBlockLabel,
    );
  }
  return {
    label: node.data.label,
    continue_on_failure: node.data.continueOnFailure,
    next_loop_on_failure: node.data.nextLoopOnFailure ?? false,
    next_block_label: nextBlockLabel,
    ignore_workflow_system_prompt:
      node.data.ignoreWorkflowSystemPrompt ?? false,
    loop_blocks: loopChildren,
    block_type: "for_loop",
    loop_variable_reference: node.data.loopVariableReference,
    complete_if_empty: node.data.completeIfEmpty,
    data_schema: JSONSafeOrString(node.data.dataSchema),
    loop_over_parameter_key: node.data.loopValue ?? "",
    ...docFieldsFromNodeData(node.data),
  };
}

// A branch's last block in `visiting` has its inherited merge decided further
// up the call stack, so it counts as having none. `decided` reuses a merge only
// while none of the blocks it consulted is in `visiting`.
type InheritedMergeWalk = {
  visiting: Set<string>;
  consulted: Set<string>;
  decided: Map<string, { label: string | null; consulted: Set<string> }>;
  index?: GraphIndex;
};

type GraphIndex = {
  nodes: Array<AppNode>;
  edges: Array<Edge>;
  byId: Map<string, AppNode>;
  byLabel: Map<string, AppNode>;
  outgoing: Map<string, Array<Edge>>;
  branchHeads: Map<string, string | null>;
};

function newInheritedMergeWalk(): InheritedMergeWalk {
  return { visiting: new Set(), consulted: new Set(), decided: new Map() };
}

// The index keeps reach checks from rescanning nodes and edges at every step,
// which would make saving a long chain of conditionals cubic.
function graphIndex(
  walk: InheritedMergeWalk,
  nodes: Array<AppNode>,
  edges: Array<Edge>,
): GraphIndex {
  if (walk.index?.nodes === nodes && walk.index.edges === edges) {
    return walk.index;
  }
  const byLabel = new Map<string, AppNode>();
  for (const n of nodes) {
    if (isWorkflowBlockNode(n) && !byLabel.has(n.data.label)) {
      byLabel.set(n.data.label, n);
    }
  }
  const outgoing = new Map<string, Array<Edge>>();
  for (const e of edges) {
    const list = outgoing.get(e.source);
    if (list) {
      list.push(e);
    } else {
      outgoing.set(e.source, [e]);
    }
  }
  walk.index = {
    nodes,
    edges,
    byId: new Map(nodes.map((n) => [n.id, n])),
    byLabel,
    outgoing,
    branchHeads: new Map(),
  };
  return walk.index;
}

// Follows the links the backend follows when deciding to skip a merge link:
// each block's next, including the merge a branch's last block inherits, and a
// conditional's branch heads but not its own next.
function labelReachesNode(
  startLabel: string,
  nodeId: string,
  nodes: Array<AppNode>,
  edges: Array<Edge>,
  walk: InheritedMergeWalk,
): boolean {
  const index = graphIndex(walk, nodes, edges);
  const seen = new Set<string>();
  const pending: Array<string | null> = [startLabel];
  while (pending.length > 0) {
    const label = pending.pop();
    const node = label == null ? undefined : index.byLabel.get(label);
    if (!node || seen.has(node.id)) {
      continue;
    }
    if (node.id === nodeId) {
      return true;
    }
    seen.add(node.id);
    if (node.type === "conditional") {
      for (const branch of (node as ConditionalNode).data.branches) {
        const key = branchKey(node.id, branch.id);
        if (!index.branchHeads.has(key)) {
          index.branchHeads.set(
            key,
            getConditionalBranchNodeSequence(
              node.id,
              branch.id,
              nodes,
              edges,
            )[0]?.data.label ?? null,
          );
        }
        pending.push(index.branchHeads.get(key) ?? null);
      }
      continue;
    }
    pending.push(
      findNextBlockLabel(node.id, nodes, edges, walk, {
        followInheritedMerge: true,
      }),
    );
  }
  return false;
}

function branchKey(conditionalNodeId: string, branchId: string): string {
  return `${conditionalNodeId}\u0000${branchId}`;
}

export function findNextBlockLabel(
  nodeId: string,
  nodes: Array<AppNode>,
  edges: Array<Edge>,
  walk: InheritedMergeWalk = newInheritedMergeWalk(),
  { followInheritedMerge = false }: { followInheritedMerge?: boolean } = {},
): string | null {
  const index = graphIndex(walk, nodes, edges);
  const currentNode = index.byId.get(nodeId);

  // Helper: get conditional node's merge label
  const getConditionalMergeLabel = (): string | null => {
    if (!currentNode || !isWorkflowBlockNode(currentNode)) {
      return null;
    }
    // A loaded null that still ends its branch saves as null. Null and the merge label run the same unless the runtime
    // skips the link because the merge already reaches this block, and then null keeps the run ending where it did.
    const { conditionalNodeId: ownerId, conditionalBranchId } =
      currentNode.data;
    if (
      !followInheritedMerge &&
      currentNode.type !== "conditional" &&
      ownerId &&
      conditionalBranchId &&
      currentNode.data.loadedNextLabel === null &&
      currentNode.data.loadedBranchKey ===
        branchKey(ownerId, conditionalBranchId)
    ) {
      return null;
    }

    // If this node itself is a conditional, compute merge label from edges
    // (not node.data.mergeLabel which may be stale from deserialization)
    if (currentNode.type === "conditional") {
      return findConditionalMergeLabel(
        currentNode as ConditionalNode,
        nodes,
        edges,
      );
    }

    const conditionalNodeId = currentNode.data.conditionalNodeId;
    if (!conditionalNodeId) {
      return null;
    }
    walk.consulted.add(nodeId);
    if (walk.visiting.has(nodeId)) {
      return null;
    }
    const cached = walk.decided.get(nodeId);
    if (cached && ![...cached.consulted].some((id) => walk.visiting.has(id))) {
      cached.consulted.forEach((id) => walk.consulted.add(id));
      return cached.label;
    }

    // A merge point that already reaches this block would close a loop, so
    // fall back to the merge of the conditional enclosing that one.
    const outerConsulted = walk.consulted;
    walk.consulted = new Set();
    let label: string | null = null;
    let enclosingId: string | null | undefined = conditionalNodeId;
    while (enclosingId) {
      const conditionalNode = index.byId.get(enclosingId);
      if (!conditionalNode || !isWorkflowBlockNode(conditionalNode)) {
        break;
      }
      const mergeLabel = findNextBlockLabel(enclosingId, nodes, edges, walk);
      if (!mergeLabel) {
        break;
      }
      // The backend never skips an explicit next, so an authored link to this merge stays even if it loops.
      if (mergeLabel === currentNode.data.loadedNextLabel) {
        label = mergeLabel;
        break;
      }
      walk.visiting.add(nodeId);
      const reaches = labelReachesNode(mergeLabel, nodeId, nodes, edges, walk);
      walk.visiting.delete(nodeId);
      if (!reaches) {
        label = mergeLabel;
        break;
      }
      enclosingId = conditionalNode.data.conditionalNodeId;
    }
    const consulted = walk.consulted;
    walk.consulted = outerConsulted;
    consulted.forEach((id) => outerConsulted.add(id));
    if (![...consulted].some((id) => walk.visiting.has(id))) {
      walk.decided.set(nodeId, { label, consulted });
    }
    return label;
  };

  // Find the outgoing edge from this node. Synthetic edges are display-only
  // (see the finally-block chaining in getElements) and must never become a
  // real next_block_label.
  const outgoingEdge = index.outgoing
    .get(nodeId)
    ?.find((edge) => !isSyntheticEdge(edge));

  if (!outgoingEdge) {
    // No outgoing edge - check if this node is inside a conditional branch
    // If so, it should merge to the conditional's merge point
    return getConditionalMergeLabel();
  }

  // Follow edges until we find a workflow block (skip NodeAdder, Start nodes)
  let currentTargetId = outgoingEdge.target;
  const visited = new Set<string>();
  const maxIterations = 100; // Prevent infinite loops
  let iterations = 0;

  while (currentTargetId && iterations < maxIterations) {
    if (visited.has(currentTargetId)) {
      // Cycle detected
      return null;
    }
    visited.add(currentTargetId);
    iterations++;

    const targetNode = index.byId.get(currentTargetId);

    if (!targetNode) {
      return null;
    }

    // If we found a workflow block node, return its label
    if (isWorkflowBlockNode(targetNode)) {
      return targetNode.data.label;
    }

    // If it's a utility node (NodeAdder, Start), keep following edges
    if (targetNode.type === "nodeAdder" || targetNode.type === "start") {
      const nextEdge = index.outgoing.get(currentTargetId)?.[0];
      if (!nextEdge) {
        // Reached end of edges at a utility node
        // If the original node is inside a conditional branch, look up the conditional's merge point
        return getConditionalMergeLabel();
      }
      currentTargetId = nextEdge.target;
      continue;
    }

    // Unknown node type
    return null;
  }

  return null;
}

// A kept null branch end runs on to its conditional's merge, so it ends the workflow only when there is no merge.
export function terminalBlockLabels(
  nodes: Array<AppNode>,
  edges: Array<Edge>,
): Array<string> {
  const walk = newInheritedMergeWalk();
  const { byLabel } = graphIndex(walk, nodes, edges);
  return getWorkflowBlocks(nodes, edges)
    .map((block) => block.label)
    .filter((label) => {
      const node = byLabel.get(label);
      return (
        node !== undefined &&
        findNextBlockLabel(node.id, nodes, edges, walk, {
          followInheritedMerge: true,
        }) === null
      );
    });
}

// Navigation blocks used to default to `{ model_name: "" }`, which is not an override.
function blockModelOverride(
  model: WorkflowModel | null | undefined,
): WorkflowModel | null {
  return model?.model_name ? model : null;
}

function getWorkflowBlock(
  node: WorkflowBlockNode,
  nodes: Array<AppNode>,
  edges: Array<Edge>,
  walk: InheritedMergeWalk,
): BlockYAML {
  const storedEmail = storedEmailNodeFor(node);
  if (storedEmail) return getWorkflowBlock(storedEmail, nodes, edges, walk);
  // Compute next_block_label from edges/graph structure
  const nextBlockLabel = findNextBlockLabel(node.id, nodes, edges, walk);

  const base = {
    label: node.data.label,
    continue_on_failure: node.data.continueOnFailure,
    next_loop_on_failure: node.data.nextLoopOnFailure ?? false,
    model: blockModelOverride(node.data.model),
    next_block_label: nextBlockLabel,
    ignore_workflow_system_prompt:
      node.data.ignoreWorkflowSystemPrompt ?? false,
    ...docFieldsFromNodeData(node.data),
  };
  switch (node.type) {
    case "task": {
      return {
        ...base,
        block_type: "task",
        url: node.data.url,
        title: node.data.label,
        navigation_goal: node.data.navigationGoal,
        data_extraction_goal: node.data.dataExtractionGoal,
        complete_criterion: node.data.completeCriterion,
        terminate_criterion: node.data.terminateCriterion,
        data_schema: JSONSafeOrString(node.data.dataSchema),
        error_code_mapping: JSONParseSafe(node.data.errorCodeMapping) as Record<
          string,
          string
        > | null,
        ...(node.data.maxRetries !== null && {
          max_retries: node.data.maxRetries,
        }),
        max_steps_per_run: node.data.maxStepsOverride,
        complete_on_download: node.data.allowDownloads,
        download_suffix: node.data.downloadSuffix,
        parameter_keys: node.data.parameterKeys,
        totp_identifier: node.data.totpIdentifier,
        totp_verification_url: node.data.totpVerificationUrl,
        disable_cache: node.data.disableCache ?? false,
        include_action_history_in_verification:
          node.data.includeActionHistoryInVerification,
        ...(node.data.completeVerification !== undefined && {
          complete_verification: node.data.completeVerification,
        }),
        ...engineYAML(node.data.engine, node.data.enginePinned),
      };
    }
    case "taskv2": {
      return {
        ...base,
        block_type: "task_v2",
        prompt: node.data.prompt,
        max_steps: node.data.maxSteps,
        totp_identifier: node.data.totpIdentifier,
        totp_verification_url: node.data.totpVerificationUrl,
        url: node.data.url,
        disable_cache: node.data.disableCache ?? false,
      };
    }
    case "validation": {
      return {
        ...base,
        block_type: "validation",
        complete_criterion: node.data.completeCriterion,
        terminate_criterion: node.data.terminateCriterion,
        error_code_mapping: JSONParseSafe(node.data.errorCodeMapping) as Record<
          string,
          string
        > | null,
        parameter_keys: node.data.parameterKeys,
        ...engineYAML(node.data.engine, node.data.enginePinned),
      };
    }
    case "human_interaction": {
      return {
        ...base,
        block_type: "human_interaction",
        instructions: node.data.instructions,
        positive_descriptor: node.data.positiveDescriptor,
        negative_descriptor: node.data.negativeDescriptor,
        timeout_seconds: node.data.timeoutSeconds,
        recipients: node.data.recipients
          .split(",")
          .map((recipient) => recipient.trim()),
        subject: node.data.subject,
        body: node.data.body,
        body_format: node.data.bodyFormat,
        sender: node.data.sender === "" ? EMAIL_BLOCK_SENDER : node.data.sender,
      };
    }
    case "action": {
      return {
        ...base,
        block_type: "action",
        title: node.data.label,
        navigation_goal: node.data.navigationGoal,
        error_code_mapping: JSONParseSafe(node.data.errorCodeMapping) as Record<
          string,
          string
        > | null,
        url: node.data.url,
        ...(node.data.maxRetries !== null && {
          max_retries: node.data.maxRetries,
        }),
        complete_on_download: node.data.allowDownloads,
        download_suffix: node.data.downloadSuffix,
        parameter_keys: node.data.parameterKeys,
        totp_identifier: node.data.totpIdentifier,
        totp_verification_url: node.data.totpVerificationUrl,
        disable_cache: node.data.disableCache ?? false,
        ...(node.data.selector !== undefined && {
          selector: node.data.selector,
        }),
        ...(node.data.aiFallback !== undefined && {
          ai_fallback: node.data.aiFallback,
        }),
        ...engineYAML(node.data.engine, node.data.enginePinned),
      };
    }
    case "navigation": {
      // If engine is SkyvernV2, convert to task_v2 block
      if (node.data.engine === RunEngine.SkyvernV2) {
        return {
          ...base,
          block_type: "task_v2",
          prompt: node.data.prompt,
          max_steps: node.data.maxSteps,
          totp_identifier: node.data.totpIdentifier,
          totp_verification_url: node.data.totpVerificationUrl,
          url: node.data.url,
          disable_cache: node.data.disableCache ?? false,
        };
      }
      // Otherwise, create a navigation block
      return {
        ...base,
        block_type: "navigation",
        title: node.data.label,
        navigation_goal: node.data.navigationGoal,
        error_code_mapping: JSONParseSafe(node.data.errorCodeMapping) as Record<
          string,
          string
        > | null,
        url: node.data.url,
        ...(node.data.maxRetries !== null && {
          max_retries: node.data.maxRetries,
        }),
        max_steps_per_run: node.data.maxStepsOverride,
        complete_on_download: node.data.allowDownloads,
        download_suffix: node.data.downloadSuffix,
        parameter_keys: node.data.parameterKeys,
        totp_identifier: node.data.totpIdentifier,
        totp_verification_url: node.data.totpVerificationUrl,
        disable_cache: node.data.disableCache ?? false,
        complete_criterion: node.data.completeCriterion,
        terminate_criterion: node.data.terminateCriterion,
        ...engineYAML(node.data.engine, node.data.enginePinned),
        include_action_history_in_verification:
          node.data.includeActionHistoryInVerification,
        ...(node.data.completeVerification !== undefined && {
          complete_verification: node.data.completeVerification,
        }),
        ...(node.data.completeCriterionIsUntrusted !== undefined && {
          complete_criterion_is_untrusted:
            node.data.completeCriterionIsUntrusted,
        }),
      };
    }
    case "extraction": {
      return {
        ...base,
        block_type: "extraction",
        url: node.data.url,
        title: node.data.label,
        data_extraction_goal: node.data.dataExtractionGoal,
        data_schema: JSONSafeOrString(node.data.dataSchema),
        ...(node.data.maxRetries !== null && {
          max_retries: node.data.maxRetries,
        }),
        max_steps_per_run: node.data.maxStepsOverride,
        parameter_keys: node.data.parameterKeys,
        disable_cache: node.data.disableCache ?? false,
        ...engineYAML(node.data.engine, node.data.enginePinned),
        // export_data_schema (like export_file_name/export_records below) is
        // saved regardless of export_enabled -- the backend already no-ops on
        // all three while export is off, and gating persistence here would
        // silently drop an authored schema the next time the toggle flips.
        export_enabled: node.data.exportEnabled ?? false,
        export_data_schema: JSONParseSafe(node.data.exportDataSchema),
        export_file_name: node.data.exportFileName || null,
        export_records: node.data.exportRecords || null,
      };
    }
    case "login": {
      return {
        ...base,
        block_type: "login",
        title: node.data.label,
        navigation_goal: node.data.navigationGoal,
        error_code_mapping: JSONParseSafe(node.data.errorCodeMapping) as Record<
          string,
          string
        > | null,
        url: node.data.url,
        ...(node.data.maxRetries !== null && {
          max_retries: node.data.maxRetries,
        }),
        max_steps_per_run: node.data.maxStepsOverride,
        parameter_keys: node.data.parameterKeys,
        totp_identifier: node.data.totpIdentifier,
        totp_verification_url: node.data.totpVerificationUrl,
        disable_cache: node.data.disableCache ?? false,
        complete_criterion: node.data.completeCriterion,
        terminate_criterion: node.data.terminateCriterion,
        include_action_history_in_verification:
          node.data.includeActionHistoryInVerification,
        ...(node.data.completeVerification !== undefined && {
          complete_verification: node.data.completeVerification,
        }),
        ...(node.data.skipSavedProfile !== undefined && {
          skip_saved_profile: node.data.skipSavedProfile,
        }),
        ...engineYAML(node.data.engine, node.data.enginePinned),
      };
    }
    case "wait": {
      return {
        ...base,
        block_type: "wait",
        wait_sec: Number(node.data.waitInSeconds),
      };
    }
    case "computerUse": {
      return {
        ...base,
        block_type: "computer_use",
        navigation_goal: node.data.navigationGoal,
        max_steps_per_run: node.data.maxStepsOverride,
        parameter_keys: node.data.parameterKeys,
        complete_criterion: node.data.completeCriterion,
        terminate_criterion: node.data.terminateCriterion,
        ...(node.data.engine !== null && { engine: node.data.engine }),
        ...(node.data.maxRetries !== null && {
          max_retries: node.data.maxRetries,
        }),
      };
    }
    case "terminate": {
      return {
        ...base,
        block_type: "terminate",
        reason: node.data.reason,
        error_code: node.data.errorCode.trim() || null,
      };
    }
    case "agentStep": {
      const approvedDestinations = approvedDestinationsFromText(
        node.data.approvedDestinations,
        node.data.tools,
      );
      return {
        ...base,
        block_type: "agent_step",
        prompt: node.data.prompt,
        data_schema: JSONSafeOrString(node.data.dataSchema),
        max_turns: node.data.maxTurns,
        tools: node.data.tools,
        error_code_mapping: JSONParseSafe(
          node.data.errorCodeMapping ?? "null",
        ) as Record<string, string> | null,
        ...(approvedDestinations && {
          approved_destinations: approvedDestinations,
        }),
        ...(node.data.allowOpenDestinationsAfterPrivateRead && {
          allow_open_destinations_after_private_read: true,
        }),
        parameter_keys: node.data.parameterKeys,
      };
    }
    case "fileDownload": {
      return {
        ...base,
        block_type: "file_download",
        title: node.data.label,
        navigation_goal: node.data.navigationGoal,
        error_code_mapping: JSONParseSafe(node.data.errorCodeMapping) as Record<
          string,
          string
        > | null,
        url: node.data.url,
        ...(node.data.maxRetries !== null && {
          max_retries: node.data.maxRetries,
        }),
        max_steps_per_run: node.data.maxStepsOverride,
        download_suffix: node.data.downloadSuffix,
        parameter_keys: node.data.parameterKeys,
        totp_identifier: node.data.totpIdentifier,
        totp_verification_url: node.data.totpVerificationUrl,
        disable_cache: node.data.disableCache ?? false,
        ...engineYAML(node.data.engine, node.data.enginePinned),
        download_timeout: node.data.downloadTimeout, // seconds
        ...(node.data.downloadTarget &&
          node.data.downloadTarget !== "website" && {
            download_target: node.data.downloadTarget,
            path: node.data.path,
            prompt: node.data.prompt,
            continue_on_empty: node.data.continueOnEmpty ?? false,
            google_credential_id: node.data.googleCredentialId ?? "",
            ...(node.data.downloadTarget === "s3" && {
              s3_bucket: node.data.s3Bucket ?? "",
              aws_access_key_id: node.data.awsAccessKeyId ?? "",
              aws_secret_access_key: node.data.awsSecretAccessKey ?? "",
              region_name: node.data.regionName ?? "",
              // An unset endpoint must serialize as null, not "": botocore rejects an empty
              // endpoint_url outright instead of defaulting to AWS the way region_name does.
              endpoint_url: node.data.endpointUrl || null,
            }),
            ...(node.data.downloadTarget === "azure" && {
              azure_storage_account_name:
                node.data.azureStorageAccountName ?? "",
              azure_storage_account_key: node.data.azureStorageAccountKey ?? "",
              azure_tenant_id: node.data.azureTenantId ?? "",
              azure_client_id: node.data.azureClientId ?? "",
              azure_client_secret: node.data.azureClientSecret ?? "",
              azure_blob_container_name: node.data.azureBlobContainerName ?? "",
            }),
            ...(node.data.downloadTarget === "google_drive" && {
              google_drive_folder_id: node.data.googleDriveFolderId ?? "",
            }),
          }),
        ...((node.data.downloadTarget === "sftp" ||
          node.data.sftpSourcePath) && {
          sftp_host: node.data.sftpHost ?? "",
          sftp_port:
            node.data.sftpPort && Number.isFinite(Number(node.data.sftpPort))
              ? Number(node.data.sftpPort)
              : null,
          sftp_username: node.data.sftpUsername ?? "",
          sftp_password: node.data.sftpPassword ?? "",
          sftp_private_key: node.data.sftpPrivateKey ?? "",
          sftp_private_key_passphrase: node.data.sftpPrivateKeyPassphrase ?? "",
          sftp_host_key: node.data.sftpHostKey ?? "",
          ...(node.data.downloadTarget === "sftp" && {
            sftp_remote_path: node.data.sftpRemotePath ?? "",
          }),
          ...(node.data.sftpSourcePath && {
            sftp_source_path: node.data.sftpSourcePath,
          }),
        }),
      };
    }
    case "sendEmail": {
      if (
        node.data.transport === "gmail" ||
        node.data.transport === "outlook"
      ) {
        // Connected accounts send without a sender or SMTP settings.
        return {
          ...base,
          block_type: "send_email",
          transport: node.data.transport,
          credential_id: node.data.credentialId || null,
          ...(node.data.credentialSource === "nango"
            ? {
                credential_source: "nango",
                connection_id: node.data.connectionId || null,
              }
            : {}),
          sender: "",
          recipients: splitEmailList(node.data.recipients),
          cc: splitEmailList(node.data.cc),
          bcc: splitEmailList(node.data.bcc),
          subject: node.data.subject,
          body: node.data.body,
          body_format: node.data.bodyFormat,
          file_attachments: splitEmailList(node.data.fileAttachments),
          ...(node.data.transport === "gmail" &&
            node.data.replyToMessageId &&
            node.data.credentialSource !== "nango" && {
              reply_to_message_id: node.data.replyToMessageId,
            }),
        };
      }
      return {
        ...base,
        block_type: "send_email",
        body: node.data.body,
        body_format: node.data.bodyFormat,
        file_attachments: splitEmailList(node.data.fileAttachments),
        recipients: node.data.recipients
          .split(",")
          .map((recipient) => recipient.trim()),
        subject: node.data.subject,
        sender: node.data.sender === "" ? EMAIL_BLOCK_SENDER : node.data.sender,
        smtp_host_secret_parameter_key: node.data.smtpHostSecretParameterKey,
        smtp_port_secret_parameter_key: node.data.smtpPortSecretParameterKey,
        smtp_username_secret_parameter_key:
          node.data.smtpUsernameSecretParameterKey,
        smtp_password_secret_parameter_key:
          node.data.smtpPasswordSecretParameterKey,
        custom_smtp_host: node.data.customSmtpHost ?? null,
        custom_smtp_port:
          node.data.customSmtpPort && node.data.customSmtpPort !== ""
            ? parseInt(node.data.customSmtpPort, 10)
            : null,
        custom_smtp_username: node.data.customSmtpUsername ?? null,
        custom_smtp_password: node.data.customSmtpPassword ?? null,
      };
    }
    case "codeBlock": {
      return {
        ...base,
        block_type: "code",
        parameter_keys: node.data.parameterKeys,
        code: node.data.code,
        error_code_mapping: JSONParseSafe(
          node.data.errorCodeMapping ?? "null",
        ) as Record<string, string> | null,
        prompt: node.data.prompt,
        steps: node.data.steps,
        data_schema: JSONSafeOrStringAllowArrays(node.data.dataSchema),
        user_owned_goal: node.data.userOwnedGoal,
        goal_needs_regeneration: node.data.goalNeedsRegeneration,
        code_edited_by_hand: node.data.codeEditedByHand,
        totp_verification_url: node.data.totpVerificationUrl,
      };
    }
    case "dataExport": {
      return {
        ...base,
        block_type: "data_export",
        data: node.data.data,
        data_schema: JSONParseSafe(node.data.dataSchema) ?? {},
        file_name: node.data.fileName || null,
        parameter_keys: node.data.parameterKeys,
      };
    }
    case "download": {
      return {
        ...base,
        block_type: "download_to_s3",
        url: node.data.url,
      };
    }
    case "upload": {
      return {
        ...base,
        block_type: "upload_to_s3",
        path: node.data.path,
      };
    }
    case "fileUpload": {
      return {
        ...base,
        block_type: "file_upload",
        path: node.data.path,
        prompt: node.data.prompt,
        storage_type: node.data.storageType,
        s3_bucket: node.data.s3Bucket ?? "",
        aws_access_key_id: node.data.awsAccessKeyId ?? "",
        aws_secret_access_key: node.data.awsSecretAccessKey ?? "",
        region_name: node.data.regionName ?? "",
        // An unset endpoint must serialize as null, not "": botocore rejects an empty
        // endpoint_url outright instead of defaulting to AWS the way region_name does.
        endpoint_url: node.data.endpointUrl || null,
        azure_storage_account_name: node.data.azureStorageAccountName ?? "",
        azure_storage_account_key: node.data.azureStorageAccountKey ?? "",
        azure_tenant_id: node.data.azureTenantId ?? "",
        azure_client_id: node.data.azureClientId ?? "",
        azure_client_secret: node.data.azureClientSecret ?? "",
        azure_blob_container_name: node.data.azureBlobContainerName ?? "",
        google_credential_id: node.data.googleCredentialId ?? "",
        google_drive_folder_id: node.data.googleDriveFolderId ?? "",
        google_drive_save_as_sheet: node.data.googleDriveSaveAsSheet ?? false,
        sftp_host: node.data.sftpHost ?? "",
        sftp_port:
          node.data.sftpPort && Number.isFinite(Number(node.data.sftpPort))
            ? Number(node.data.sftpPort)
            : null,
        sftp_username: node.data.sftpUsername ?? "",
        sftp_password: node.data.sftpPassword ?? "",
        sftp_private_key: node.data.sftpPrivateKey ?? "",
        sftp_private_key_passphrase: node.data.sftpPrivateKeyPassphrase ?? "",
        sftp_remote_path: node.data.sftpRemotePath ?? "",
        sftp_host_key: node.data.sftpHostKey ?? "",
      };
    }
    case "fileParser": {
      return {
        ...base,
        block_type: "file_url_parser",
        file_url: node.data.fileUrl,
        file_type: node.data.fileType,
        json_schema: JSONParseSafe(node.data.jsonSchema),
        worksheet: node.data.worksheet || null,
        force_ocr: node.data.forceOcr ?? false,
      };
    }
    case "textPrompt": {
      return {
        ...base,
        block_type: "text_prompt",
        llm_key: "",
        prompt: node.data.prompt,
        json_schema: JSONParseSafe(node.data.jsonSchema),
        parameter_keys: node.data.parameterKeys,
      };
    }
    case "pdfParser": {
      return {
        ...base,
        block_type: "pdf_parser",
        file_url: node.data.fileUrl,
        json_schema: JSONParseSafe(node.data.jsonSchema),
      };
    }
    case "url": {
      return {
        ...base,
        block_type: "goto_url",
        url: node.data.url,
      };
    }
    case "web_search": {
      return {
        ...base,
        block_type: "web_search",
        query: node.data.query,
        provider: node.data.provider,
        num_results: node.data.numResults,
        prompt: node.data.prompt || null,
        error_code_mapping: JSONParseSafe(node.data.errorCodeMapping) as Record<
          string,
          string
        > | null,
        no_results_error_code: null,
        no_match_error_code: null,
        json_schema: JSONParseSafe(node.data.jsonSchema),
        parameter_keys: node.data.parameterKeys,
      };
    }
    case "http_request": {
      return {
        ...base,
        block_type: "http_request",
        method: node.data.method,
        url: node.data.url,
        headers: JSONParseSafe(node.data.headers) as Record<
          string,
          string
        > | null,
        body: JSONParseSafe(node.data.body) as Record<string, unknown> | null,
        files: (() => {
          const parsed = JSONParseSafe(node.data.files) as Record<
            string,
            string
          > | null;
          // Convert empty object to null to match backend's "if not self.files" check
          if (parsed && Object.keys(parsed).length === 0) {
            return null;
          }
          return parsed;
        })(),
        timeout: node.data.timeout,
        follow_redirects: node.data.followRedirects,
        parameter_keys: node.data.parameterKeys,
        download_filename: node.data.downloadFilename || null,
        save_response_as_file: node.data.saveResponseAsFile,
        secret_response_paths: serializeSecretResponsePaths(
          node.data.secretResponsePaths ?? [],
        ),
        max_retries: node.data.maxRetries ?? 0,
        retry_delay_seconds: node.data.retryDelaySeconds ?? 5,
        retry_non_idempotent: node.data.retryNonIdempotent ?? false,
      };
    }
    case "printPage": {
      return {
        ...base,
        block_type: "print_page",
        capture_format: node.data.captureFormat ?? "pdf",
        include_timestamp: node.data.includeTimestamp,
        custom_filename: node.data.customFilename || null,
        format: node.data.format,
        landscape: node.data.landscape,
        print_background: node.data.printBackground,
        parameter_keys: node.data.parameterKeys,
      };
    }
    case "pdfFill": {
      return {
        ...base,
        block_type: "pdf_fill",
        file_url: node.data.fileUrl,
        prompt: node.data.prompt,
        payload: JSONSafeOrStringAllowArrays(node.data.payload),
        llm_key: node.data.llmKey || null,
        parameter_keys: node.data.parameterKeys,
      };
    }
    case "splitPdf": {
      return {
        ...base,
        block_type: "split_pdf",
        file_url: node.data.fileUrl,
        prompt: node.data.prompt,
        llm_key: node.data.llmKey || null,
        parameter_keys: node.data.parameterKeys,
      };
    }
    case "workflowTrigger": {
      const parsedPayload = JSONParseSafe(node.data.payload) as Record<
        string,
        unknown
      > | null;
      return {
        ...base,
        block_type: "workflow_trigger",
        workflow_permanent_id: node.data.workflowPermanentId,
        payload:
          parsedPayload && Object.keys(parsedPayload).length > 0
            ? parsedPayload
            : null,
        wait_for_completion: node.data.waitForCompletion,
        browser_session_id: node.data.browserSessionId || null,
        use_parent_browser_session: node.data.useParentBrowserSession,
        parameter_keys: node.data.parameterKeys,
      };
    }
    case "emailInbox": {
      const keepOrganize =
        node.data.organizeAction == null ||
        node.data.emailClient === "gmail" ||
        node.data.credentialSource !== "nango";
      return {
        ...base,
        block_type: "email_inbox",
        email_client: node.data.emailClient,
        credential_id: node.data.credentialId || null,
        credential_source: node.data.credentialSource ?? "native",
        connection_id: node.data.connectionId || null,
        folder: node.data.folder,
        prompt: node.data.prompt,
        sender: node.data.sender || null,
        subject: node.data.subject || null,
        newer_than_days: node.data.newerThanDays,
        max_results: node.data.maxResults,
        include_body: node.data.includeBody,
        download_attachments: node.data.downloadAttachments,
        ...(node.data.messageId &&
          node.data.emailClient === "gmail" &&
          node.data.credentialSource !== "nango" && {
            message_id: node.data.messageId,
          }),
        ...(keepOrganize &&
          node.data.organizeAction !== undefined && {
            organize_action: node.data.organizeAction,
          }),
        ...(node.data.triggerEmail &&
          node.data.organizeAction != null &&
          node.data.emailClient === "gmail" &&
          node.data.credentialSource !== "nango" && { trigger_email: true }),
        ...(keepOrganize &&
          node.data.organizeLabel !== undefined && {
            organize_label: node.data.organizeLabel,
          }),
        ...(node.data.unreadOnly && { unread_only: true }),
        ...(node.data.skipLabel.trim() && {
          skip_label: node.data.skipLabel.trim(),
        }),
        ...(node.data.receivedSinceRunStart && {
          received_since_run_start: true,
        }),
        ...(node.data.receivedAfter.trim() && {
          received_after: node.data.receivedAfter.trim(),
        }),
        ...(node.data.maxWaitSeconds != null && {
          max_wait_seconds: node.data.maxWaitSeconds,
        }),
        ...(node.data.skipKnownSenders &&
          node.data.organizeAction != null &&
          node.data.emailClient === "gmail" &&
          node.data.credentialSource !== "nango" && {
            skip_known_senders: true,
          }),
        // The editor shows neither field, so an edit that rules one out is refused on save instead of dropping it.
        ...(node.data.skipSenders.length > 0 && {
          skip_senders: node.data.skipSenders,
        }),
        ...(node.data.checkedLabel && {
          checked_label: node.data.checkedLabel,
        }),
        parameter_keys: node.data.parameterKeys,
      };
    }
    case "googleSheetsRead": {
      return {
        ...base,
        block_type: "google_sheets_read",
        spreadsheet_url: node.data.spreadsheetUrl,
        sheet_name: node.data.sheetName || null,
        range: node.data.range || null,
        credential_id: node.data.credentialId || null,
        has_header_row: node.data.hasHeaderRow,
        parameter_keys: node.data.parameterKeys,
      };
    }
    case "powerBIQuery": {
      return {
        ...base,
        block_type: "powerbi_query",
        credential_source: node.data.credentialSource ?? "native",
        connection_id: node.data.connectionId,
        dataset_id: node.data.datasetId,
        query: node.data.query,
        max_rows: node.data.maxRows,
        parameter_keys: node.data.parameterKeys,
      };
    }
    case "googleSheetsWrite": {
      let parsedColumnMapping: Record<string, string> | null = null;
      if (node.data.columnMapping) {
        try {
          parsedColumnMapping = JSON.parse(node.data.columnMapping);
        } catch {
          // ignore invalid JSON
        }
      }
      return {
        ...base,
        block_type: "google_sheets_write",
        spreadsheet_url: node.data.spreadsheetUrl,
        sheet_name: node.data.sheetName || null,
        range: node.data.range || null,
        credential_id: node.data.credentialId || null,
        write_mode: node.data.writeMode,
        values: node.data.values,
        column_mapping: parsedColumnMapping,
        create_sheet_if_missing: node.data.createSheetIfMissing,
        parameter_keys: node.data.parameterKeys,
      };
    }
    case "integrationAction": {
      return {
        ...base,
        block_type: "integration_action",
        integration_id: node.data.integrationId,
        action_id: node.data.actionId,
        connection_id: node.data.connectionId || null,
        inputs: node.data.inputs,
        parameter_keys: node.data.parameterKeys,
      };
    }
    case "conditional": {
      return serializeConditionalBlock(node as ConditionalNode, nodes, edges);
    }
    default: {
      throw new Error(
        `Invalid node type, '${node.type}', for getWorkflowBlock`,
      );
    }
  }
}

// Branch children follow their conditional in branch order, so blocks[] does
// not depend on node array order, which layout reshuffles on every branch tab
// switch (hidden nodes move last).
function conditionalBranchChildren(
  node: AppNode,
  nodes: Array<AppNode>,
  edges: Array<Edge>,
): Array<WorkflowBlockNode> {
  if (!isConditionalNode(node)) {
    return [];
  }
  return node.data.branches.flatMap((branch) =>
    getConditionalBranchNodeSequence(node.id, branch.id, nodes, edges).flatMap(
      (child) => [child, ...conditionalBranchChildren(child, nodes, edges)],
    ),
  );
}

function getOrderedChildrenBlocks(
  nodes: Array<AppNode>,
  edges: Array<Edge>,
  parentId: string,
  walk: InheritedMergeWalk = newInheritedMergeWalk(),
): Array<BlockYAML> {
  const nodesById = new Map(nodes.map((n) => [n.id, n]));
  const includedIds = new Set<string>();

  const hasAncestor = (nodeId: string | null, ancestorId: string): boolean => {
    let current = nodeId ? nodesById.get(nodeId) : undefined;
    while (current) {
      if (current.parentId === ancestorId) {
        return true;
      }
      current = current.parentId ? nodesById.get(current.parentId) : undefined;
    }
    return false;
  };

  // This prevents nested loop children from being added to the parent loop.
  const isInsideIncludedLoop = (nodeId: string): boolean => {
    let current = nodesById.get(nodeId);
    while (current?.parentId) {
      const parent = nodesById.get(current.parentId);
      if (parent?.type === "loop" && includedIds.has(parent.id)) {
        return true;
      }
      current = parent;
    }
    return false;
  };

  const parentNode = nodes.find((node) => node.id === parentId);
  if (!parentNode) {
    return [];
  }
  const blockStartNode = nodes.find(
    (node) => node.type === "start" && node.parentId === parentId,
  );
  if (!blockStartNode) {
    return [];
  }
  const firstChildId = edges.find(
    (edge) => edge.source === blockStartNode.id,
  )?.target;
  const firstChild = nodes.find((node) => node.id === firstChildId);
  if (!firstChild || !isWorkflowBlockNode(firstChild)) {
    return [];
  }

  const children: Array<BlockYAML> = [];
  const pushChild = (node: WorkflowBlockNode) => {
    includedIds.add(node.id);
    if (node.type === "loop") {
      children.push(
        serializeLoopNodeToYAML(
          node as LoopNode,
          getOrderedChildrenBlocks(nodes, edges, node.id, walk),
          findNextBlockLabel(node.id, nodes, edges, walk),
        ),
      );
    } else {
      children.push(getWorkflowBlock(node, nodes, edges, walk));
    }
  };
  let currentNode: WorkflowBlockNode | undefined = firstChild;
  while (currentNode) {
    pushChild(currentNode);
    conditionalBranchChildren(currentNode, nodes, edges)
      .filter((child) => !includedIds.has(child.id))
      .forEach(pushChild);
    const nextId = edges.find(
      (edge) => edge.source === currentNode?.id,
    )?.target;
    const next = nodes.find((node) => node.id === nextId);
    currentNode = next && isWorkflowBlockNode(next) ? next : undefined;
  }

  // Add any additional workflow block nodes that belong under this parent (e.g., conditional branches)
  nodes.forEach((node) => {
    if (!isWorkflowBlockNode(node)) {
      return;
    }
    if (includedIds.has(node.id)) {
      return;
    }
    if (!hasAncestor(node.id, parentId)) {
      return;
    }
    if (isInsideIncludedLoop(node.id)) {
      return;
    }
    pushChild(node);
  });

  return children;
}

function getWorkflowBlocksUtil(
  nodes: Array<AppNode>,
  edges: Array<Edge>,
): Array<BlockYAML> {
  const nodesById = new Map(nodes.map((n) => [n.id, n]));
  const walk = newInheritedMergeWalk();

  const isInsideLoop = (nodeId: string): boolean => {
    let current = nodesById.get(nodeId);
    while (current?.parentId) {
      const parent = nodesById.get(current.parentId);
      if (parent?.type === "loop") {
        return true;
      }
      current = parent;
    }
    return false;
  };

  const emit = (node: AppNode): BlockYAML | null => {
    if (node.type === "loop") {
      const nextBlockLabel = findNextBlockLabel(node.id, nodes, edges, walk);
      return serializeLoopNodeToYAML(
        node as LoopNode,
        getOrderedChildrenBlocks(nodes, edges, node.id, walk),
        nextBlockLabel,
      );
    }
    if (isWorkflowBlockNode(node)) {
      return getWorkflowBlock(node as WorkflowBlockNode, nodes, edges, walk);
    }
    return null;
  };

  const result: Array<BlockYAML> = [];
  const includedIds = new Set<string>();

  // Phase 1: walk the top-level chain from the workflow start node via
  // edges so blocks[] array order matches the next_block_label chain. This
  // keeps the persisted form in chain order for BE consumers that still rely
  // on array position (the FE loader now resolves the chain via adjacency).
  const workflowStartNode = nodes.find(
    (node) => node.type === "start" && !node.parentId,
  );
  if (workflowStartNode) {
    let cursorId: string | undefined = edges.find(
      (edge) => edge.source === workflowStartNode.id,
    )?.target;
    const visited = new Set<string>();
    while (cursorId && !visited.has(cursorId)) {
      visited.add(cursorId);
      const cursorNode = nodesById.get(cursorId);
      if (!cursorNode || cursorNode.type === "nodeAdder") {
        break;
      }
      for (const node of [
        cursorNode,
        ...conditionalBranchChildren(cursorNode, nodes, edges),
      ]) {
        const emitted = includedIds.has(node.id) ? null : emit(node);
        if (emitted) {
          result.push(emitted);
          includedIds.add(node.id);
        }
      }
      const currentId: string = cursorId;
      cursorId = edges.find((edge) => edge.source === currentId)?.target;
    }
  }

  // Phase 2: append any remaining top-level-eligible blocks the chain walk
  // did not visit (e.g. a branch child no branch chain reaches). Their
  // relative position in blocks[] is load-irrelevant; getElements discovers
  // them via reconstructConditionalStructure keyed off conditionalNodeId
  // rather than array order.
  nodes.forEach((node) => {
    if (includedIds.has(node.id)) return;
    if (node.type === "start" || node.type === "nodeAdder") return;
    if (isInsideLoop(node.id)) return;

    const isConditionalBranchNode =
      isWorkflowBlockNode(node) && Boolean(node.data.conditionalNodeId);
    if (node.parentId && !isConditionalBranchNode) return;

    const emitted = emit(node);
    if (emitted) {
      result.push(emitted);
    }
  });

  return result;
}

function getWorkflowBlocks(
  nodes: Array<AppNode>,
  edges: Array<Edge>,
): Array<BlockYAML> {
  return getWorkflowBlocksUtil(nodes, edges);
}

function blocksByLabel<T extends { label: string }>(
  blocks: Array<T>,
  out: Map<string, Record<string, unknown>> = new Map(),
): Map<string, Record<string, unknown>> {
  for (const block of blocks) {
    out.set(block.label, block);
    if ("loop_blocks" in block && Array.isArray(block.loop_blocks)) {
      blocksByLabel(block.loop_blocks, out);
    }
  }
  return out;
}

// Every save regenerates branch ids, and the branches editor adds a default branch on render when the saved
// list has none; one that routes where the block itself routes is a no-op, so neither counts as an edit.
function comparableField(
  block: Record<string, unknown>,
  key: string,
  savedHasDefault: boolean,
): string {
  const value = block[key];
  if (key !== "branch_conditions" || !Array.isArray(value)) {
    return JSON.stringify(value);
  }
  return JSON.stringify(
    (value as Array<BranchCondition>)
      .filter(
        (branch) =>
          savedHasDefault ||
          !branch.is_default ||
          (branch.next_block_label != null &&
            branch.next_block_label !== block.next_block_label),
      )
      .map((branch) => ({ ...branch, id: undefined })),
  );
}

// Fields the save rewrites on purpose: web search folds legacy error codes into the new ones, and a Gmail
// send drops download-directory attachments. A new save-time migration must add its fields here too.
const SAVE_MIGRATED_FIELDS: Record<string, Array<string>> = {
  web_search: [
    "error_code_mapping",
    "no_results_error_code",
    "no_match_error_code",
  ],
  send_email: ["file_attachments"],
};

const loadedBlockBaselines = new WeakMap<
  Array<WorkflowBlock>,
  Map<string, Record<string, unknown>>
>();

// Loading a block normalizes fields the editor has no control for (title becomes the label, null becomes "",
// defaults get filled in), so a field still in that form was not edited and keeps its saved value.
function keepUneditedBlockFields(
  blocks: Array<BlockYAML>,
  workflow: WorkflowApiResponse,
): Array<BlockYAML> {
  const savedBlocks = workflow.workflow_definition.blocks;
  let loaded = loadedBlockBaselines.get(savedBlocks);
  if (!loaded) {
    const { nodes, edges } = getElements(
      savedBlocks,
      apiWorkflowToSettings(workflow),
      true,
      workflowEffectiveDefaultEngine(workflow, appQueryClient),
    );
    loaded = blocksByLabel(getWorkflowBlocks(nodes, edges));
    loadedBlockBaselines.set(savedBlocks, loaded);
  }
  const saved = blocksByLabel(savedBlocks);
  // Routing, block_type and model always save as built: a v1 definition links blocks by list order and the save
  // upgrades it to v2, where a null next_block_label ends the run; an empty model is dropped on purpose.
  const kept = new Set(["block_type", "next_block_label", "model"]);
  if ((workflow.workflow_definition.version ?? 1) < 2) {
    kept.add("branch_conditions");
  }
  const restore = (current: Array<BlockYAML>): Array<BlockYAML> =>
    current.map((block) => {
      const built = block as Record<string, unknown>;
      const before = loaded.get(block.label);
      // A label now on a block of another type (a type switch or a reused label) has nothing to restore.
      const savedBlock = saved.get(block.label);
      const original =
        savedBlock?.block_type === block.block_type ? savedBlock : undefined;
      const savedHasDefault =
        Array.isArray(original?.branch_conditions) &&
        (original.branch_conditions as Array<BranchCondition>).some(
          (branch) => branch.is_default,
        );
      // Export needs a schema, so the default one the editor shows is kept once export is on.
      const exportNeedsSchema = built.export_enabled === true;
      const fields = Object.entries(built).map(([key, value]) => {
        if (key === "loop_blocks" && Array.isArray(value)) {
          return [key, restore(value)];
        }
        const unedited =
          before &&
          original &&
          !kept.has(key) &&
          !SAVE_MIGRATED_FIELDS[block.block_type]?.includes(key) &&
          !(key === "export_data_schema" && exportNeedsSchema) &&
          key in original &&
          comparableField(built, key, savedHasDefault) ===
            comparableField(before, key, savedHasDefault);
        return [key, unedited ? original[key] : value];
      });
      return Object.fromEntries(fields) as BlockYAML;
    });
  return restore(blocks);
}

function getWorkflowSettings(nodes: Array<AppNode>): WorkflowSettings {
  const defaultSettings = {
    totpVerificationUrl: null,
    totpIdentifier: null,
    adaptiveCaching: false,
    generateScriptOnTerminal: false,
    persistBrowserSession: false,
    reuseBrowserSession: false,
    pinSavedSessionIp: false,
    browserProfileId: null,
    browserProfileKey: null,
    proxyLocation: ProxyLocation.Residential,
    webhookCallbackUrl: null,
    model: null,
    maxScreenshotScrolls: null,
    maxElapsedTimeMinutes: null,
    extraHttpHeaders: null,
    cdpConnectHeaders: null,
    runWith: "agent",
    codeVersion: 2,
    scriptCacheKey: null,
    aiFallback: true,
    maskSecrets: false,
    runSequentially: false,
    sequentialKey: null,
    finallyBlockLabel: null,
    workflowSystemPrompt: null,
    errorCodeMapping: null,
    retryPolicy: null,
  };
  const startNodes = nodes.filter(isStartNode);
  const startNodeWithWorkflowSettings = startNodes.find(
    (node) => node.data.withWorkflowSettings,
  );
  if (!startNodeWithWorkflowSettings) {
    return defaultSettings;
  }
  const data = startNodeWithWorkflowSettings.data;
  if (isWorkflowStartNodeData(data)) {
    return {
      totpVerificationUrl: data.totpVerificationUrl,
      totpIdentifier: data.totpIdentifier,
      adaptiveCaching: data.adaptiveCaching,
      generateScriptOnTerminal: data.generateScriptOnTerminal,
      persistBrowserSession: data.persistBrowserSession,
      reuseBrowserSession: data.reuseBrowserSession,
      pinSavedSessionIp: data.pinSavedSessionIp,
      browserProfileId: data.browserProfileId,
      browserProfileKey: data.browserProfileKey,
      proxyLocation: data.proxyLocation,
      webhookCallbackUrl: data.webhookCallbackUrl || null,
      model: data.model,
      maxScreenshotScrolls: data.maxScreenshotScrolls,
      maxElapsedTimeMinutes: data.maxElapsedTimeMinutes,
      extraHttpHeaders:
        data.extraHttpHeaders && typeof data.extraHttpHeaders === "object"
          ? JSON.stringify(data.extraHttpHeaders)
          : data.extraHttpHeaders,
      cdpConnectHeaders:
        data.cdpConnectHeaders && typeof data.cdpConnectHeaders === "object"
          ? JSON.stringify(data.cdpConnectHeaders)
          : data.cdpConnectHeaders,
      runWith: data.runWith,
      browserType: data.browserType ?? null,
      codeVersion: data.codeVersion,
      scriptCacheKey: data.scriptCacheKey,
      aiFallback: data.aiFallback,
      maskSecrets: data.maskSecrets,
      runSequentially: data.runSequentially,
      sequentialKey: data.sequentialKey,
      finallyBlockLabel: data.finallyBlockLabel ?? null,
      workflowSystemPrompt: data.workflowSystemPrompt ?? null,
      errorCodeMapping: data.errorCodeMapping ?? null,
      retryPolicy: normalizeRetryPolicy(data.retryPolicy),
    };
  }
  return defaultSettings;
}

function generateNodeLabel(
  existingLabels: Array<string>,
  parameterKeys: readonly string[] = [],
) {
  for (let i = 1; ; i++) {
    const label = NEW_NODE_LABEL_PREFIX + i;
    if (
      !existingLabels.includes(label) &&
      !getLabelOutputParameterKeyCollision(label, parameterKeys)
    ) {
      return label;
    }
  }
}

function convertEchoParameters(
  parameters: Array<Parameter>,
): Array<ParameterYAML> {
  // Output parameters are generated from block labels; the API rejects them in YAML requests.
  return parameters
    .filter((parameter) => parameter.parameter_type === "aws_secret")
    .map((parameter) => ({
      key: parameter.key,
      description: parameter.description,
      parameter_type: parameter.parameter_type,
      aws_key: parameter.aws_key,
    }));
}

function getOutputParameterKey(label: string) {
  return label + "_output";
}

function isOutputParameterKey(value: string) {
  return value.endsWith("_output");
}

function getBlockNameOfOutputParameterKey(value: string) {
  if (isOutputParameterKey(value)) {
    return value.substring(0, value.length - 7);
  }
  return value;
}

// Jinja-reference helpers live in a standalone module (`./jinjaReferences`)
// so test code can import them without transitively loading the editor
// runtime (node registry, AxiosClient, React Query hooks). The re-exports
// below keep existing in-repo call sites (rename flow, parameter-key
// updater) compiling unchanged; source of truth is `jinjaReferences.ts`.

/**
 * Replaces all jinja-style references to a variable across all nodes.
 * Handles patterns like {{oldKey}}, {{oldKey.field}}, {{oldKey | filter}}.
 * Returns a new array of nodes with updated data (immutable).
 *
 * Note: This only handles inline {{ variable }} references in string fields.
 * The parameterKeys array should be updated separately.
 */
function replaceJinjaReferenceInNodes<T extends Node>(
  nodes: T[],
  oldKey: string,
  newKey: string,
): T[] {
  return nodes.map((node) => {
    if (!node.data) {
      return node;
    }
    return {
      ...node,
      data: transformStringFieldsInObject(
        node.data,
        (text) => replaceJinjaReference(text, oldKey, newKey),
        SKIP_KEYS_FOR_JINJA_CHECK,
      ),
    };
  });
}

/**
 * Removes a key from all nodes' parameterKeys arrays and handles special cases.
 * Used when deleting a block output or parameter.
 *
 * @param nodes - Array of nodes to process
 * @param keyToRemove - The key to remove from parameterKeys arrays
 * @param deletedBlockLabel - Optional label of deleted block (for finallyBlockLabel cleanup)
 * @returns New array of nodes with the key removed
 */
function removeKeyFromNodesParameterKeys<T extends Node>(
  nodes: T[],
  keyToRemove: string,
  deletedBlockLabel?: string,
): T[] {
  return nodes.map((node) => {
    if (!node.data) {
      return node;
    }

    // Handle start node's finallyBlockLabel
    if (
      node.type === "start" &&
      deletedBlockLabel &&
      (node.data as Record<string, unknown>).withWorkflowSettings &&
      (node.data as Record<string, unknown>).finallyBlockLabel ===
        deletedBlockLabel
    ) {
      return {
        ...node,
        data: {
          ...node.data,
          finallyBlockLabel: null,
        },
      } as T;
    }

    // Handle loop node's loopVariableReference
    if (node.type === "loop") {
      const loopData = node.data as Record<string, unknown>;
      return {
        ...node,
        data: {
          ...node.data,
          loopVariableReference:
            loopData.loopVariableReference === keyToRemove
              ? ""
              : loopData.loopVariableReference,
          loopValue:
            loopData.loopValue === keyToRemove ? "" : loopData.loopValue,
          ...(Array.isArray(loopData.parameterKeys) && {
            parameterKeys: loopData.parameterKeys.filter(
              (key) => key !== keyToRemove,
            ),
          }),
        },
      } as T;
    }

    // Handle parameterKeys for all other node types
    const parameterKeys = (node.data as Record<string, unknown>)
      .parameterKeys as Array<string> | null | undefined;
    if (parameterKeys !== undefined) {
      return {
        ...node,
        data: {
          ...node.data,
          parameterKeys: parameterKeys?.filter((key) => key !== keyToRemove),
        },
      } as T;
    }

    return node;
  });
}

function getUpdatedNodesAfterLabelUpdateForParameterKeys(
  id: string,
  newLabel: string,
  nodes: Array<Node>,
): Array<Node> {
  const labelUpdatedNode = nodes.find((node) => node.id === id);
  if (!labelUpdatedNode) {
    return nodes;
  }
  const oldLabel = labelUpdatedNode.data.label as string;
  const oldOutputKey = getOutputParameterKey(oldLabel);
  const newOutputKey = getOutputParameterKey(newLabel);
  const rewriteLoopSource = (value: string) =>
    value === oldOutputKey ||
    value.startsWith(`${oldOutputKey}.`) ||
    value.startsWith(`${oldOutputKey}[`)
      ? newOutputKey + value.slice(oldOutputKey.length)
      : value;

  // Step 1: Update inline {{ old_output }} references to {{ new_output }}
  const nodesWithUpdatedRefs = replaceJinjaReferenceInNodes(
    nodes,
    oldOutputKey,
    newOutputKey,
  );

  // Step 2: Update parameterKeys arrays and the label of the renamed node
  return nodesWithUpdatedRefs.map((node) => {
    if (node.type === "nodeAdder" || node.type === "start") {
      // Update label if this is the node being renamed
      if (node.id === id) {
        return {
          ...node,
          data: {
            ...node.data,
            label: newLabel,
          },
        };
      }
      return node;
    }

    if (isLoopNode(node)) {
      return {
        ...node,
        data: {
          ...node.data,
          loopVariableReference: rewriteLoopSource(
            node.data.loopVariableReference,
          ),
          loopValue: rewriteLoopSource(node.data.loopValue),
          label: node.id === id ? newLabel : node.data.label,
        },
      };
    }

    // Handle parameterKeys (it's an array of key names, not jinja text)
    const parameterKeys = node.data.parameterKeys as Array<string> | null;
    const updatedParameterKeys = parameterKeys?.map((key) =>
      key === oldOutputKey ? newOutputKey : key,
    );

    return {
      ...node,
      data: {
        ...node.data,
        // Update parameterKeys if present
        ...(parameterKeys !== undefined && {
          parameterKeys: updatedParameterKeys,
        }),
        // Save reads a conditional's loaded branch targets and merge labels,
        // so they must follow renames.
        ...(node.type === "conditional" && {
          branches: (node.data.branches as Array<BranchCondition>).map(
            (branch) =>
              branch.next_block_label === oldLabel
                ? { ...branch, next_block_label: newLabel }
                : branch,
          ),
          mergeLabel:
            node.data.mergeLabel === oldLabel ? newLabel : node.data.mergeLabel,
          inferredMergeLabel:
            node.data.inferredMergeLabel === oldLabel
              ? newLabel
              : node.data.inferredMergeLabel,
        }),
        ...(node.data.loadedNextLabel === oldLabel && {
          loadedNextLabel: newLabel,
        }),
        // Update the label for the node being renamed
        label: node.id === id ? newLabel : node.data.label,
      },
    };
  });
}

function getUpdatedParametersAfterLabelUpdateForSourceParameterKey(
  id: string,
  newLabel: string,
  nodes: Array<Node>,
  parameters: ParametersState,
): ParametersState {
  const node = nodes.find((node) => node.id === id);
  if (!node) {
    return parameters;
  }
  const oldLabel = node.data.label as string;
  const oldOutputParameterKey = getOutputParameterKey(oldLabel);
  const newOutputParameterKey = getOutputParameterKey(newLabel);
  return parameters.map((parameter) => {
    if (
      parameter.parameterType === "context" &&
      parameter.sourceParameterKey === oldOutputParameterKey
    ) {
      return {
        ...parameter,
        sourceParameterKey: newOutputParameterKey,
      };
    }
    return parameter;
  });
}

function getLabelOutputParameterKeyCollision(
  label: string,
  parameterKeys: readonly string[],
) {
  const outputKey = getOutputParameterKey(label);
  return parameterKeys.includes(outputKey) ? outputKey : null;
}

function getUniqueLabelForExistingNode(
  label: string,
  existingLabels: Array<string>,
  parameterKeys: readonly string[],
) {
  const isTaken = (candidate: string) =>
    existingLabels.includes(candidate) ||
    getLabelOutputParameterKeyCollision(candidate, parameterKeys) !== null;
  if (!isTaken(label)) {
    return label;
  }
  for (let i = 2; ; i++) {
    const candidate = `${label}_${i}`;
    if (!isTaken(candidate)) {
      return candidate;
    }
  }
}

function getDefaultValueForParameterType(
  parameterType: WorkflowParameterValueType,
): unknown {
  switch (parameterType) {
    case "json": {
      return "{}";
    }
    case "string": {
      return "";
    }
    case "boolean": {
      return false;
    }
    case "float":
    case "integer": {
      return 0;
    }
    case "file_url": {
      return null;
    }
    case "credential_id": {
      return null;
    }
  }
}

function getPreviousNodeIds(
  nodes: Array<AppNode>,
  edges: Array<Edge>,
  target: string,
): Array<string> {
  const nodeIds: string[] = [];
  const node = nodes.find((node) => node.id === target);
  if (!node) {
    return nodeIds;
  }
  let current = edges.find((edge) => edge.target === target);
  if (current) {
    while (current) {
      nodeIds.push(current.source);
      current = edges.find((edge) => edge.target === current!.source);
    }
  }
  if (!node.parentId) {
    return nodeIds;
  }
  return [...nodeIds, ...getPreviousNodeIds(nodes, edges, node.parentId)];
}

function getAvailableOutputParameterKeys(
  nodes: Array<AppNode>,
  edges: Array<Edge>,
  id: string,
): Array<string> {
  const previousNodeIds = getPreviousNodeIds(nodes, edges, id);
  const previousNodes = nodes.filter((node) =>
    previousNodeIds.includes(node.id),
  );
  const labels = previousNodes
    .filter(isWorkflowBlockNode)
    .map((node) => node.data.label);
  const outputParameterKeys = labels.map((label) =>
    getOutputParameterKey(label),
  );

  return outputParameterKeys;
}

// Mirrors google_drive_service.extract_file_reference, which accepts a bare file id as
// well as a Drive URL, and lowercases the host before comparing it. A templated URL can
// still resolve to a Drive link at run time, so treat it as a maybe.
const bareDriveFileId = /^[A-Za-z0-9_-]+$/;
// Publish-to-web Doc links (/document/d/e/<public-id>) are not Drive file ids.
const driveFilePathByHost: Record<string, RegExp> = {
  "drive.google.com": /^\/file\/(?:u\/\d+\/)?d\/[A-Za-z0-9_-]+(?:\/|$)/,
  "docs.google.com":
    /^\/document\/(?:u\/\d+\/)?d\/(?!e(?:\/|$))[A-Za-z0-9_-]+(?:\/|$)/,
};

function urlMayBeGoogleDrive(url: string): boolean {
  const candidate = url.trim();
  if (candidate.includes("{{") || bareDriveFileId.test(candidate)) {
    return true;
  }

  try {
    const parsed = new URL(candidate);
    const segments = parsed.pathname.split("/").filter(Boolean);
    const queryIds = parsed.searchParams.getAll("id").filter(Boolean);
    return (
      parsed.protocol === "https:" &&
      ((driveFilePathByHost[parsed.hostname]?.test(parsed.pathname) ?? false) ||
        (parsed.hostname === "drive.google.com" &&
          segments.length === 1 &&
          (segments[0] === "open" || segments[0] === "uc") &&
          queryIds.length === 1 &&
          bareDriveFileId.test(queryIds[0]!)))
    );
  } catch {
    return false;
  }
}

// Mirrors the blocks in block.py that actually reach BaseTaskBlock.execute and so leave
// a browser page behind. Subclassing BaseTaskBlock is not enough on its own, so two of
// them are absent: HumanInteractionBlock overrides execute and never calls up, and
// ValidationBlock terminates at task order 0 rather than running — and when it is not
// first, whatever browser block preceded it already answers this question.
function leavesBrowserState(node: AppNode, nodes: Array<AppNode>): boolean {
  switch (node.type) {
    case "task":
    case "action":
    case "extraction":
    case "login":
    case "url":
      return true;
    case "fileDownload":
      // An SFTP source bypasses super().execute entirely, so it leaves no page.
      if (node.data.sftpSourcePath) return false;
      // A Drive source download is fetched through the Drive API and skips
      // super().execute entirely, so it leaves no page for a later block to
      // start from. A maybe counts as the Drive path, which keeps the warning.
      return !(
        node.data.downloadTarget !== "website" &&
        Boolean(node.data.googleCredentialId) &&
        urlMayBeGoogleDrive(node.data.url)
      );
    case "navigation":
      return node.data.engine !== RunEngine.SkyvernV2;
    case "loop":
      // A container itself navigates nothing; its children do. A loop that runs zero times opens nothing
      // either; counting it anyway is a deliberate approximation that can only hide this warning.
      return nodes.some(
        (child) =>
          child.parentId === node.id && leavesBrowserState(child, nodes),
      );
    case "conditional":
      // Only the matched branch runs, so a page is open afterwards only when
      // every branch opens one and a default branch catches the no-match case.
      return (
        node.data.branches.some((branch) => branch.is_default) &&
        node.data.branches.every((branch) =>
          nodes.some(
            (child) =>
              child.parentId === node.id &&
              isWorkflowBlockNode(child) &&
              child.data.conditionalBranchId === branch.id &&
              leavesBrowserState(child, nodes),
          ),
        )
      );
    default:
      return false;
  }
}

function isFirstBrowserTaskBlock(
  nodes: Array<AppNode>,
  edges: Array<Edge>,
  id: string,
): boolean {
  return !getPreviousNodeIds(nodes, edges, id).some((nodeId) => {
    const node = nodes.find((node) => node.id === nodeId);
    if (!node) return false;
    return leavesBrowserState(node, nodes);
  });
}

// A page-opening block with an empty URL field starts on whatever page the run has open.
function opensPageWithoutUrl(node: AppNode, nodes: Array<AppNode>): boolean {
  switch (node.type) {
    case "task":
    case "navigation":
    case "action":
    case "extraction":
    case "login":
    case "url":
    case "fileDownload":
      return node.data.url.trim() === "" && leavesBrowserState(node, nodes);
    default:
      return false;
  }
}

// A run starts on about:blank, so the backend fails a first page-opening block that has no
// URL (MissingStarterUrl).
function isMissingRequiredStartUrl(
  nodes: Array<AppNode>,
  edges: Array<Edge>,
  id: string,
): boolean {
  const node = nodes.find((node) => node.id === id);
  return (
    node !== undefined &&
    opensPageWithoutUrl(node, nodes) &&
    isFirstBrowserTaskBlock(nodes, edges, id)
  );
}

/** The ids `isMissingRequiredStartUrl` holds for, found in one pass over the graph. */
function startUrlRequiredIds(
  nodes: Array<AppNode>,
  edges: Array<Edge>,
): Set<string> {
  const byId = new Map(nodes.map((node) => [node.id, node]));
  // `getPreviousNodeIds` follows the first edge into each node.
  const sourceOf = new Map<string, string>();
  for (const edge of edges)
    if (!sourceOf.has(edge.target)) sourceOf.set(edge.target, edge.source);
  const leaves = new Map<string, boolean>();
  const leavesById = (id: string) => {
    let value = leaves.get(id);
    if (value === undefined) {
      const node = byId.get(id);
      value = node !== undefined && leavesBrowserState(node, nodes);
      leaves.set(id, value);
    }
    return value;
  };
  // Whether a page is open before `id` runs: its predecessors, then its container's. Walked with an explicit stack, as
  // a chain of thousands of steps would overflow a recursive walk.
  const opened = new Map<string, boolean>();
  const visiting = new Set<string>();
  const openedBefore = (first: string): boolean => {
    const stack = [first];
    while (stack.length) {
      const id = stack[stack.length - 1]!;
      const source = sourceOf.get(id);
      const parentId = byId.get(id)?.parentId;
      if (visiting.has(id)) {
        visiting.delete(id);
        opened.set(
          id,
          (source !== undefined &&
            (leavesById(source) || opened.get(source) === true)) ||
            (parentId !== undefined && opened.get(parentId) === true),
        );
        stack.pop();
      } else if (opened.has(id)) {
        stack.pop();
      } else {
        // A cycle is an invalid graph (it would loop forever in `getPreviousNodeIds`). This provisional false is
        // memoized for the nodes visited mid-cycle, so there the result can depend on iteration order.
        opened.set(id, false);
        visiting.add(id);
        if (parentId !== undefined && !opened.has(parentId))
          stack.push(parentId);
        if (source !== undefined && !leavesById(source) && !opened.has(source))
          stack.push(source);
      }
    }
    return opened.get(first) === true;
  };
  const ids = new Set<string>();
  for (const node of nodes)
    if (opensPageWithoutUrl(node, nodes) && !openedBefore(node.id))
      ids.add(node.id);
  return ids;
}

function convertParametersToParameterYAML(
  parameters: Array<Exclude<Parameter, OutputParameter>>,
): Array<ParameterYAML> {
  return parameters
    .map((parameter) => {
      const base = {
        key: parameter.key,
        description: parameter.description,
        parameter_type: parameter.parameter_type,
      };
      switch (parameter.parameter_type) {
        case WorkflowParameterTypes.AWS_Secret: {
          return {
            ...base,
            parameter_type: WorkflowParameterTypes.AWS_Secret,
            aws_key: parameter.aws_key,
          };
        }
        case WorkflowParameterTypes.Bitwarden_Login_Credential: {
          return {
            ...base,
            parameter_type: WorkflowParameterTypes.Bitwarden_Login_Credential,
            bitwarden_collection_id: parameter.bitwarden_collection_id,
            bitwarden_item_id: parameter.bitwarden_item_id,
            url_parameter_key: parameter.url_parameter_key,
            totp_identifier: parameter.totp_identifier,
            bitwarden_client_id_aws_secret_key:
              parameter.bitwarden_client_id_aws_secret_key,
            bitwarden_client_secret_aws_secret_key:
              parameter.bitwarden_client_secret_aws_secret_key,
            bitwarden_master_password_aws_secret_key:
              parameter.bitwarden_master_password_aws_secret_key,
          };
        }
        case WorkflowParameterTypes.Bitwarden_Sensitive_Information: {
          return {
            ...base,
            parameter_type:
              WorkflowParameterTypes.Bitwarden_Sensitive_Information,
            bitwarden_collection_id: parameter.bitwarden_collection_id,
            bitwarden_identity_key: parameter.bitwarden_identity_key,
            bitwarden_identity_fields: parameter.bitwarden_identity_fields,
            bitwarden_client_id_aws_secret_key:
              parameter.bitwarden_client_id_aws_secret_key,
            bitwarden_client_secret_aws_secret_key:
              parameter.bitwarden_client_secret_aws_secret_key,
            bitwarden_master_password_aws_secret_key:
              parameter.bitwarden_master_password_aws_secret_key,
          };
        }
        case WorkflowParameterTypes.Bitwarden_Credit_Card_Data: {
          return {
            ...base,
            parameter_type: WorkflowParameterTypes.Bitwarden_Credit_Card_Data,
            bitwarden_collection_id: parameter.bitwarden_collection_id,
            bitwarden_item_id: parameter.bitwarden_item_id,
            bitwarden_client_id_aws_secret_key:
              parameter.bitwarden_client_id_aws_secret_key,
            bitwarden_client_secret_aws_secret_key:
              parameter.bitwarden_client_secret_aws_secret_key,
            bitwarden_master_password_aws_secret_key:
              parameter.bitwarden_master_password_aws_secret_key,
          };
        }
        case WorkflowParameterTypes.Context: {
          return {
            ...base,
            parameter_type: WorkflowParameterTypes.Context,
            source_parameter_key: parameter.source.key,
          };
        }
        case WorkflowParameterTypes.Workflow: {
          // Convert default values to strings for backend when needed
          let defaultValue = parameter.default_value;
          if (
            parameter.workflow_parameter_type === "boolean" &&
            typeof parameter.default_value === "boolean"
          ) {
            defaultValue = String(parameter.default_value);
          } else if (
            (parameter.workflow_parameter_type === "integer" ||
              parameter.workflow_parameter_type === "float") &&
            (typeof parameter.default_value === "number" ||
              typeof parameter.default_value === "string")
          ) {
            defaultValue =
              parameter.default_value === null
                ? parameter.default_value
                : String(parameter.default_value);
          }

          return {
            ...base,
            parameter_type: WorkflowParameterTypes.Workflow,
            workflow_parameter_type: parameter.workflow_parameter_type,
            default_value: defaultValue,
            ...(parameter.sensitivity
              ? { sensitivity: parameter.sensitivity }
              : {}),
          };
        }
        case WorkflowParameterTypes.Credential: {
          return {
            ...base,
            parameter_type: WorkflowParameterTypes.Credential,
            credential_id: parameter.credential_id,
            credential_ids: parameter.credential_ids ?? null,
            selection_strategy: parameter.selection_strategy ?? null,
            fallback_credential_ids: parameter.fallback_credential_ids ?? null,
            fallback_trigger: parameter.fallback_trigger ?? null,
          };
        }
        case WorkflowParameterTypes.OnePassword: {
          return {
            ...base,
            parameter_type: WorkflowParameterTypes.OnePassword,
            vault_id: parameter.vault_id,
            item_id: parameter.item_id,
            totp_field_name: parameter.totp_field_name,
            totp_identifier: parameter.totp_identifier,
          };
        }
        case WorkflowParameterTypes.Azure_Vault_Credential: {
          return {
            ...base,
            parameter_type: WorkflowParameterTypes.Azure_Vault_Credential,
            vault_name: parameter.vault_name,
            username_key: parameter.username_key,
            password_key: parameter.password_key,
            totp_secret_key: parameter.totp_secret_key,
          };
        }
      }
    })
    .filter(Boolean);
}

function clone<T>(objectToClone: T): T {
  return JSON.parse(JSON.stringify(objectToClone));
}

export function upgradeWorkflowDefinitionToVersionTwo(
  blocks: Array<BlockYAML>,
  currentVersion?: number | null,
): { blocks: Array<BlockYAML>; version: number } {
  const clonedBlocks = clone(blocks);
  const baseVersion = currentVersion ?? 1;

  // Just ensure version is at least 2
  // next_block_label values are already correctly computed by getWorkflowBlocks from the graph
  const targetVersion = baseVersion >= 2 ? baseVersion : 2;

  return { blocks: clonedBlocks, version: targetVersion };
}

export function foldWebSearchErrorCodeMapping(
  block: Pick<
    WebSearchBlockYAML,
    "error_code_mapping" | "no_results_error_code" | "no_match_error_code"
  >,
): Record<string, string> | null {
  const mapping = new Map(Object.entries(block.error_code_mapping ?? {}));
  const noResultsCode = block.no_results_error_code?.trim();
  const noMatchCode = block.no_match_error_code?.trim();
  const legacyEntries = [
    [noResultsCode, "The search returned no results."],
    [noMatchCode, "No search result satisfies the Prompt."],
  ] as const;
  for (const [code, description] of legacyEntries) {
    if (
      !code ||
      Array.from(code).length > 128 ||
      /\p{C}/u.test(code) ||
      mapping.has(code)
    ) {
      continue;
    }
    mapping.set(
      code,
      noResultsCode === noMatchCode
        ? "The search returned no results, or no search result satisfies the Prompt."
        : description,
    );
  }
  return mapping.size ? Object.fromEntries(mapping) : null;
}

function convertBlocksToBlockYAML(
  blocks: Array<WorkflowBlock>,
  effectiveDefaultEngine?: RunEngine | null,
): Array<BlockYAML> {
  return blocks.map((block) => {
    const base = {
      label: block.label,
      continue_on_failure: block.continue_on_failure,
      next_loop_on_failure: block.next_loop_on_failure,
      model: blockModelOverride(block.model),
      next_block_label: block.next_block_label,
      ignore_workflow_system_prompt:
        block.ignore_workflow_system_prompt ?? false,
      ...docFieldsFromNodeData(docFieldsFromBlock(block)),
    };
    switch (block.block_type) {
      case "task": {
        const blockYaml: TaskBlockYAML = {
          ...base,
          block_type: "task",
          title: block.title,
          url: block.url,
          navigation_goal: block.navigation_goal,
          data_extraction_goal: block.data_extraction_goal,
          complete_criterion: block.complete_criterion,
          terminate_criterion: block.terminate_criterion,
          complete_verification: block.complete_verification,
          data_schema: block.data_schema,
          error_code_mapping: block.error_code_mapping,
          max_retries: block.max_retries,
          max_steps_per_run: block.max_steps_per_run,
          complete_on_download: block.complete_on_download,
          download_suffix: block.download_suffix,
          parameter_keys: (block.parameters ?? []).map((p) => p.key),
          totp_identifier: block.totp_identifier,
          totp_verification_url: block.totp_verification_url,
          disable_cache: block.disable_cache ?? false,
          include_action_history_in_verification:
            block.include_action_history_in_verification,
          ...blockEngineYAML(block, effectiveDefaultEngine),
        };
        return blockYaml;
      }
      case "task_v2": {
        const blockYaml: Taskv2BlockYAML = {
          ...base,
          block_type: "task_v2",
          prompt: block.prompt,
          url: block.url,
          max_steps: block.max_steps,
          max_iterations: block.max_iterations,
          totp_identifier: block.totp_identifier,
          totp_verification_url: block.totp_verification_url,
          disable_cache: block.disable_cache ?? false,
        };
        return blockYaml;
      }
      case "validation": {
        const blockYaml: ValidationBlockYAML = {
          ...base,
          block_type: "validation",
          complete_criterion: block.complete_criterion,
          terminate_criterion: block.terminate_criterion,
          error_code_mapping: block.error_code_mapping,
          max_steps_per_run: block.max_steps_per_run,
          without_page_information: block.without_page_information,
          parameter_keys: (block.parameters ?? []).map((p) => p.key),
          ...blockEngineYAML(block, effectiveDefaultEngine),
        };
        return blockYaml;
      }
      case "conditional": {
        const blockYaml: ConditionalBlockYAML = {
          ...base,
          block_type: "conditional",
          branch_conditions: block.branch_conditions.map((condition) => ({
            ...condition,
            criteria: condition.criteria
              ? {
                  ...condition.criteria,
                }
              : null,
          })),
        };
        return blockYaml;
      }
      case "human_interaction": {
        const blockYaml: HumanInteractionBlockYAML = {
          ...base,
          block_type: "human_interaction",
          // --
          instructions: block.instructions,
          positive_descriptor: block.positive_descriptor,
          negative_descriptor: block.negative_descriptor,
          timeout_seconds: block.timeout_seconds,
          // --
          sender: block.sender,
          recipients: block.recipients,
          subject: block.subject,
          body: block.body,
          body_format: block.body_format,
        };
        return blockYaml;
      }
      case "action": {
        const blockYaml: ActionBlockYAML = {
          ...base,
          block_type: "action",
          url: block.url,
          title: block.title,
          navigation_goal: block.navigation_goal,
          selector: block.selector,
          ai_fallback: block.ai_fallback,
          error_code_mapping: block.error_code_mapping,
          max_retries: block.max_retries,
          max_steps_per_run: block.max_steps_per_run,
          complete_on_download: block.complete_on_download,
          download_suffix: block.download_suffix,
          parameter_keys: (block.parameters ?? []).map((p) => p.key),
          totp_identifier: block.totp_identifier,
          totp_verification_url: block.totp_verification_url,
          disable_cache: block.disable_cache ?? false,
          ...blockEngineYAML(block, effectiveDefaultEngine),
        };
        return blockYaml;
      }
      case "navigation": {
        const blockYaml: NavigationBlockYAML = {
          ...base,
          block_type: "navigation",
          url: block.url,
          title: block.title,
          ...blockEngineYAML(block, effectiveDefaultEngine),
          navigation_goal: block.navigation_goal,
          error_code_mapping: block.error_code_mapping,
          max_retries: block.max_retries,
          max_steps_per_run: block.max_steps_per_run,
          complete_on_download: block.complete_on_download,
          download_suffix: block.download_suffix,
          parameter_keys: (block.parameters ?? []).map((p) => p.key),
          totp_identifier: block.totp_identifier,
          totp_verification_url: block.totp_verification_url,
          disable_cache: block.disable_cache ?? false,
          complete_criterion: block.complete_criterion,
          terminate_criterion: block.terminate_criterion,
          complete_verification: block.complete_verification,
          complete_criterion_is_untrusted:
            block.complete_criterion_is_untrusted,
          include_action_history_in_verification:
            block.include_action_history_in_verification,
        };
        return blockYaml;
      }
      case "extraction": {
        const blockYaml: ExtractionBlockYAML = {
          ...base,
          block_type: "extraction",
          url: block.url,
          title: block.title,
          data_extraction_goal: block.data_extraction_goal,
          data_schema: block.data_schema,
          max_retries: block.max_retries,
          max_steps_per_run: block.max_steps_per_run,
          parameter_keys: (block.parameters ?? []).map((p) => p.key),
          disable_cache: block.disable_cache ?? false,
          ...blockEngineYAML(block, effectiveDefaultEngine),
          export_enabled: block.export_enabled ?? false,
          export_data_schema: block.export_data_schema ?? null,
          export_file_name: block.export_file_name ?? null,
          export_records: block.export_records ?? null,
        };
        return blockYaml;
      }
      case "login": {
        const blockYaml: LoginBlockYAML = {
          ...base,
          block_type: "login",
          url: block.url,
          title: block.title,
          navigation_goal: block.navigation_goal,
          error_code_mapping: block.error_code_mapping,
          max_retries: block.max_retries,
          max_steps_per_run: block.max_steps_per_run,
          parameter_keys: (block.parameters ?? []).map((p) => p.key),
          totp_identifier: block.totp_identifier,
          totp_verification_url: block.totp_verification_url,
          disable_cache: block.disable_cache ?? false,
          complete_criterion: block.complete_criterion,
          terminate_criterion: block.terminate_criterion,
          complete_verification: block.complete_verification,
          skip_saved_profile: block.skip_saved_profile,
          include_action_history_in_verification:
            block.include_action_history_in_verification,
          ...blockEngineYAML(block, effectiveDefaultEngine),
        };
        return blockYaml;
      }
      case "wait": {
        const blockYaml: WaitBlockYAML = {
          ...base,
          block_type: "wait",
          wait_sec: block.wait_sec,
        };
        return blockYaml;
      }
      case "computer_use": {
        const blockYaml: ComputerUseBlockYAML = {
          ...base,
          block_type: "computer_use",
          navigation_goal: block.navigation_goal,
          engine: block.engine,
          max_retries: block.max_retries,
          max_steps_per_run: block.max_steps_per_run,
          parameter_keys: (block.parameters ?? []).map((p) => p.key),
          complete_criterion: block.complete_criterion,
          terminate_criterion: block.terminate_criterion,
        };
        return blockYaml;
      }
      case "terminate": {
        const blockYaml: TerminateBlockYAML = {
          ...base,
          block_type: "terminate",
          reason: block.reason,
          error_code: block.error_code ?? null,
        };
        return blockYaml;
      }
      case "agent_step": {
        const blockYaml: AgentStepBlockYAML = {
          ...base,
          block_type: "agent_step",
          prompt: block.prompt,
          data_schema: block.data_schema,
          max_turns: block.max_turns,
          tools: block.tools ?? null,
          error_code_mapping: block.error_code_mapping ?? null,
          ...(block.approved_destinations && {
            approved_destinations: block.approved_destinations,
          }),
          ...(block.allow_open_destinations_after_private_read && {
            allow_open_destinations_after_private_read: true,
          }),
          parameter_keys: (block.parameters ?? []).map((p) => p.key),
        };
        return blockYaml;
      }
      case "file_download": {
        const blockYaml: FileDownloadBlockYAML = {
          ...base,
          block_type: "file_download",
          url: block.url,
          title: block.title,
          navigation_goal: block.navigation_goal,
          error_code_mapping: block.error_code_mapping,
          max_retries: block.max_retries,
          max_steps_per_run: block.max_steps_per_run,
          download_suffix: block.download_suffix,
          parameter_keys: (block.parameters ?? []).map((p) => p.key),
          totp_identifier: block.totp_identifier,
          totp_verification_url: block.totp_verification_url,
          disable_cache: block.disable_cache ?? false,
          ...blockEngineYAML(block, effectiveDefaultEngine),
          download_timeout: block.download_timeout ?? null, // seconds
          ...(block.download_target &&
            block.download_target !== "website" && {
              download_target: block.download_target,
              path: block.path,
              prompt: block.prompt,
              continue_on_empty: block.continue_on_empty ?? false,
              google_credential_id: block.google_credential_id ?? "",
              ...(block.download_target === "s3" && {
                s3_bucket: block.s3_bucket ?? "",
                aws_access_key_id: block.aws_access_key_id ?? "",
                aws_secret_access_key: block.aws_secret_access_key ?? "",
                region_name: block.region_name ?? "",
                endpoint_url: block.endpoint_url ?? null,
              }),
              ...(block.download_target === "azure" && {
                azure_storage_account_name:
                  block.azure_storage_account_name ?? "",
                azure_storage_account_key:
                  block.azure_storage_account_key ?? "",
                azure_tenant_id: block.azure_tenant_id ?? "",
                azure_client_id: block.azure_client_id ?? "",
                azure_client_secret: block.azure_client_secret ?? "",
                azure_blob_container_name:
                  block.azure_blob_container_name ?? "",
              }),
              ...(block.download_target === "google_drive" && {
                google_drive_folder_id: block.google_drive_folder_id ?? "",
              }),
            }),
          ...((block.download_target === "sftp" || block.sftp_source_path) && {
            sftp_host: block.sftp_host ?? "",
            sftp_port: block.sftp_port ?? null,
            sftp_username: block.sftp_username ?? "",
            sftp_password: block.sftp_password ?? "",
            sftp_private_key: block.sftp_private_key ?? "",
            sftp_private_key_passphrase:
              block.sftp_private_key_passphrase ?? "",
            sftp_host_key: block.sftp_host_key ?? "",
            ...(block.download_target === "sftp" && {
              sftp_remote_path: block.sftp_remote_path ?? "",
            }),
            ...(block.sftp_source_path && {
              sftp_source_path: block.sftp_source_path,
            }),
          }),
        };
        return blockYaml;
      }
      case "for_loop": {
        const blockYaml: ForLoopBlockYAML = {
          ...base,
          block_type: "for_loop",
          loop_over_parameter_key: block.loop_over?.key ?? "",
          loop_blocks: convertBlocksToBlockYAML(
            block.loop_blocks,
            effectiveDefaultEngine,
          ),
          loop_variable_reference: block.loop_variable_reference,
          complete_if_empty: block.complete_if_empty,
          data_schema: block.data_schema,
        };
        return blockYaml;
      }
      case "while_loop": {
        const wblock = block as WhileLoopBlock;
        const blockYaml: WhileLoopBlockYAML = {
          ...base,
          block_type: "while_loop",
          loop_blocks: convertBlocksToBlockYAML(
            wblock.loop_blocks,
            effectiveDefaultEngine,
          ),
          condition: {
            criteria_type: wblock.condition.criteria_type,
            expression: wblock.condition.expression,
            description: wblock.condition.description ?? null,
          },
        };
        return blockYaml;
      }
      case "code": {
        const blockYaml: CodeBlockYAML = {
          ...base,
          block_type: "code",
          code: block.code,
          parameter_keys: (block.parameters ?? []).map((p) => p.key),
          error_code_mapping: block.error_code_mapping ?? null,
          prompt: block.prompt,
          steps: block.steps,
          data_schema: block.data_schema,
          user_owned_goal: block.user_owned_goal,
          goal_needs_regeneration: block.goal_needs_regeneration,
          code_edited_by_hand: block.code_edited_by_hand,
          totp_verification_url: block.totp_verification_url ?? null,
        };
        return blockYaml;
      }
      case "text_prompt": {
        const blockYaml: TextPromptBlockYAML = {
          ...base,
          block_type: "text_prompt",
          llm_key: block.llm_key,
          prompt: block.prompt,
          json_schema: block.json_schema,
          parameter_keys: (block.parameters ?? []).map((p) => p.key),
        };
        return blockYaml;
      }
      case "data_export": {
        const blockYaml: DataExportBlockYAML = {
          ...base,
          block_type: "data_export",
          data: block.data,
          data_schema: block.data_schema,
          file_name: block.file_name,
          parameter_keys: (block.parameters ?? []).map((p) => p.key),
        };
        return blockYaml;
      }
      case "download_to_s3": {
        const blockYaml: DownloadToS3BlockYAML = {
          ...base,
          block_type: "download_to_s3",
          url: block.url,
        };
        return blockYaml;
      }
      case "upload_to_s3": {
        const blockYaml: UploadToS3BlockYAML = {
          ...base,
          block_type: "upload_to_s3",
          path: block.path,
        };
        return blockYaml;
      }
      case "file_upload": {
        const blockYaml: FileUploadBlockYAML = {
          ...base,
          block_type: "file_upload",
          path: block.path,
          prompt: block.prompt,
          storage_type: block.storage_type,
          s3_bucket: block.s3_bucket ?? "",
          aws_access_key_id: block.aws_access_key_id ?? "",
          aws_secret_access_key: block.aws_secret_access_key ?? "",
          region_name: block.region_name ?? "",
          endpoint_url: block.endpoint_url ?? null,
          azure_storage_account_name: block.azure_storage_account_name ?? "",
          azure_storage_account_key: block.azure_storage_account_key ?? "",
          azure_tenant_id: block.azure_tenant_id ?? "",
          azure_client_id: block.azure_client_id ?? "",
          azure_client_secret: block.azure_client_secret ?? "",
          azure_blob_container_name: block.azure_blob_container_name ?? "",
          google_credential_id: block.google_credential_id ?? "",
          google_drive_folder_id: block.google_drive_folder_id ?? "",
          google_drive_save_as_sheet: block.google_drive_save_as_sheet ?? false,
          sftp_host: block.sftp_host ?? "",
          sftp_port: block.sftp_port ?? null,
          sftp_username: block.sftp_username ?? "",
          sftp_password: block.sftp_password ?? "",
          sftp_private_key: block.sftp_private_key ?? "",
          sftp_private_key_passphrase: block.sftp_private_key_passphrase ?? "",
          sftp_remote_path: block.sftp_remote_path ?? "",
          sftp_host_key: block.sftp_host_key ?? "",
        };
        return blockYaml;
      }
      case "file_url_parser": {
        const blockYaml: FileUrlParserBlockYAML = {
          ...base,
          block_type: "file_url_parser",
          file_url: block.file_url,
          file_type: block.file_type,
          json_schema: block.json_schema,
          worksheet: block.worksheet,
          force_ocr: block.force_ocr,
        };
        return blockYaml;
      }
      case "pdf_parser": {
        const blockYaml: PDFParserBlockYAML = {
          ...base,
          block_type: "pdf_parser",
          file_url: block.file_url,
          json_schema: block.json_schema,
        };
        return blockYaml;
      }
      case "send_email": {
        const blockYaml: SendEmailBlockYAML = {
          ...base,
          block_type: "send_email",
          smtp_host_secret_parameter_key: declaredSmtpParameterKey(
            block.smtp_host,
          ),
          smtp_port_secret_parameter_key: declaredSmtpParameterKey(
            block.smtp_port,
          ),
          smtp_username_secret_parameter_key: declaredSmtpParameterKey(
            block.smtp_username,
          ),
          smtp_password_secret_parameter_key: declaredSmtpParameterKey(
            block.smtp_password,
          ),
          custom_smtp_host: block.custom_smtp_host,
          custom_smtp_port: block.custom_smtp_port,
          custom_smtp_username: block.custom_smtp_username,
          custom_smtp_password: block.custom_smtp_password,
          sender: block.sender,
          recipients: block.recipients,
          subject: block.subject,
          body: block.body,
          body_format: block.body_format,
          file_attachments: block.file_attachments,
          ...(block.transport === "gmail" || block.transport === "outlook"
            ? {
                transport: block.transport,
                credential_id: block.credential_id ?? null,
                ...(block.credential_source === "nango"
                  ? {
                      credential_source: block.credential_source,
                      connection_id: block.connection_id ?? null,
                    }
                  : {}),
                cc: block.cc ?? [],
                bcc: block.bcc ?? [],
                reply_to_message_id: block.reply_to_message_id ?? null,
              }
            : {}),
        };
        return blockYaml;
      }
      case "goto_url": {
        const blockYaml: URLBlockYAML = {
          ...base,
          block_type: "goto_url",
          url: block.url,
        };
        return blockYaml;
      }
      case "web_search": {
        const blockYaml: WebSearchBlockYAML = {
          ...base,
          block_type: "web_search",
          query: block.query,
          provider: block.provider,
          num_results: block.num_results,
          prompt: block.prompt,
          error_code_mapping: foldWebSearchErrorCodeMapping(block),
          no_results_error_code: null,
          no_match_error_code: null,
          json_schema: block.json_schema,
          parameter_keys: (block.parameters ?? []).map((p) => p.key),
        };
        return blockYaml;
      }
      case "http_request": {
        const blockYaml: HttpRequestBlockYAML = {
          ...base,
          block_type: "http_request",
          method: block.method,
          url: block.url,
          headers: block.headers,
          body: block.body,
          files: block.files,
          timeout: block.timeout,
          follow_redirects: block.follow_redirects,
          parameter_keys: (block.parameters ?? []).map((p) => p.key),
          download_filename: block.download_filename,
          save_response_as_file: block.save_response_as_file,
          secret_response_paths: serializeSecretResponsePaths(
            block.secret_response_paths ?? [],
          ),
          max_retries: block.max_retries,
          retry_delay_seconds: block.retry_delay_seconds,
          retry_non_idempotent: block.retry_non_idempotent,
        };
        return blockYaml;
      }
      case "print_page": {
        const blockYaml: PrintPageBlockYAML = {
          ...base,
          block_type: "print_page",
          capture_format: block.capture_format ?? "pdf",
          include_timestamp: block.include_timestamp,
          custom_filename: block.custom_filename,
          format: block.format,
          landscape: block.landscape,
          print_background: block.print_background,
          parameter_keys: (block.parameters ?? []).map((p) => p.key),
        };
        return blockYaml;
      }
      case "pdf_fill": {
        const blockYaml: PdfFillBlockYAML = {
          ...base,
          block_type: "pdf_fill",
          file_url: block.file_url,
          prompt: block.prompt,
          payload: block.payload,
          llm_key: block.llm_key,
          parameter_keys: (block.parameters ?? []).map((p) => p.key),
        };
        return blockYaml;
      }
      case "split_pdf": {
        const blockYaml: SplitPdfBlockYAML = {
          ...base,
          block_type: "split_pdf",
          file_url: block.file_url,
          prompt: block.prompt,
          llm_key: block.llm_key,
          parameter_keys: (block.parameters ?? []).map((p) => p.key),
        };
        return blockYaml;
      }
      case "workflow_trigger": {
        const blockYaml: WorkflowTriggerBlockYAML = {
          ...base,
          block_type: "workflow_trigger",
          workflow_permanent_id: block.workflow_permanent_id,
          payload: block.payload,
          wait_for_completion: block.wait_for_completion,
          browser_session_id: block.browser_session_id,
          use_parent_browser_session: block.use_parent_browser_session,
          parameter_keys: (block.parameters ?? []).map((p) => p.key),
        };
        return blockYaml;
      }
      case "email_inbox": {
        const blockYaml: EmailInboxBlockYAML = {
          ...base,
          block_type: "email_inbox",
          email_client: block.email_client,
          credential_id: block.credential_id,
          credential_source: block.credential_source ?? "native",
          connection_id: block.connection_id ?? null,
          folder: block.folder,
          prompt: block.prompt,
          sender: block.sender,
          subject: block.subject,
          newer_than_days: block.newer_than_days,
          max_results: block.max_results,
          include_body: block.include_body,
          download_attachments: block.download_attachments,
          message_id: block.message_id ?? null,
          ...(block.trigger_email && { trigger_email: true }),
          ...(block.organize_action !== undefined && {
            organize_action: block.organize_action,
          }),
          ...(block.organize_label !== undefined && {
            organize_label: block.organize_label,
          }),
          ...(block.unread_only && { unread_only: true }),
          ...(block.skip_label && { skip_label: block.skip_label }),
          ...(block.received_since_run_start && {
            received_since_run_start: true,
          }),
          ...(block.received_after && { received_after: block.received_after }),
          ...(block.max_wait_seconds != null && {
            max_wait_seconds: block.max_wait_seconds,
          }),
          ...(block.skip_known_senders && { skip_known_senders: true }),
          ...(block.skip_senders?.length && {
            skip_senders: block.skip_senders,
          }),
          ...(block.checked_label && { checked_label: block.checked_label }),
          parameter_keys: (block.parameters ?? []).map((p) => p.key),
        };
        return blockYaml;
      }
      case "google_sheets_read": {
        const blockYaml: GoogleSheetsReadBlockYAML = {
          ...base,
          block_type: "google_sheets_read",
          spreadsheet_url: block.spreadsheet_url,
          sheet_name: block.sheet_name,
          range: block.range,
          credential_id: block.credential_id,
          has_header_row: block.has_header_row,
          parameter_keys: (block.parameters ?? []).map((p) => p.key),
        };
        return blockYaml;
      }
      case "powerbi_query": {
        const blockYaml: PowerBIQueryBlockYAML = {
          ...base,
          block_type: "powerbi_query",
          credential_source: block.credential_source ?? "native",
          connection_id: block.connection_id,
          dataset_id: block.dataset_id,
          query: block.query,
          max_rows: block.max_rows ?? POWERBI_QUERY_DEFAULT_MAX_ROWS,
          parameter_keys: (block.parameters ?? []).map((p) => p.key),
        };
        return blockYaml;
      }
      case "google_sheets_write": {
        const blockYaml: GoogleSheetsWriteBlockYAML = {
          ...base,
          block_type: "google_sheets_write",
          spreadsheet_url: block.spreadsheet_url,
          sheet_name: block.sheet_name,
          range: block.range,
          credential_id: block.credential_id,
          write_mode: block.write_mode,
          values: block.values,
          column_mapping: block.column_mapping,
          create_sheet_if_missing: block.create_sheet_if_missing,
          parameter_keys: (block.parameters ?? []).map((p) => p.key),
        };
        return blockYaml;
      }
      case "integration_action": {
        const blockYaml: IntegrationActionBlockYAML = {
          ...base,
          block_type: "integration_action",
          integration_id: block.integration_id,
          action_id: block.action_id,
          connection_id: block.connection_id,
          inputs: block.inputs,
          parameter_keys: (block.parameters ?? []).map((p) => p.key),
        };
        return blockYaml;
      }
    }
  });
}

function convert(
  workflow: WorkflowApiResponse,
  options?: { asNewWorkflow?: boolean },
): WorkflowCreateYAMLRequest {
  const workflowDefinitionVersion = workflow.workflow_definition.version ?? 1;
  const userParameters = workflow.workflow_definition.parameters.filter(
    (parameter) => parameter.parameter_type !== WorkflowParameterTypes.Output,
  );
  return {
    title: workflow.title,
    description: workflow.description,
    proxy_location: workflow.proxy_location,
    webhook_callback_url: workflow.webhook_callback_url,
    persist_browser_session: workflow.persist_browser_session,
    reuse_browser_session: workflow.reuse_browser_session,
    pin_saved_session_ip: workflow.pin_saved_session_ip,
    browser_profile_id: workflow.browser_profile_id ?? null,
    browser_profile_key: workflow.browser_profile_key ?? null,
    model: workflow.model,
    totp_verification_url: workflow.totp_verification_url,
    totp_identifier: workflow.totp_identifier ?? null,
    max_screenshot_scrolls: workflow.max_screenshot_scrolls,
    max_elapsed_time_minutes: workflow.max_elapsed_time_minutes,
    extra_http_headers: workflow.extra_http_headers,
    cdp_connect_headers: workflow.cdp_connect_headers ?? null,
    workflow_definition: {
      version: workflowDefinitionVersion,
      error_code_mapping:
        workflow.workflow_definition.error_code_mapping ?? null,
      parameters: convertParametersToParameterYAML(userParameters),
      blocks: convertBlocksToBlockYAML(
        workflow.workflow_definition.blocks,
        options?.asNewWorkflow
          ? (workflow.effective_default_engine ?? null)
          : undefined,
      ),
      retry_policy: normalizeRetryPolicy(
        workflow.workflow_definition.retry_policy,
      ),
      finally_block_label: workflow.workflow_definition.finally_block_label,
      workflow_system_prompt:
        workflow.workflow_definition.workflow_system_prompt,
      // The editor's text view refuses these two keys, so an exported file leaves them out.
      ...(options?.asNewWorkflow && {
        completion_contract: workflow.workflow_definition.completion_contract,
        browser_settings: workflow.workflow_definition.browser_settings,
      }),
    },
    is_saved_task: workflow.is_saved_task,
    status: workflow.status,
    run_with: workflow.run_with ?? "agent",
    browser_type: workflow.browser_type ?? null,
    adaptive_caching: workflow.adaptive_caching ?? undefined,
    generate_script_on_terminal: workflow.generate_script_on_terminal ?? false,
    code_version: workflow.code_version ?? undefined,
    cache_key: workflow.cache_key,
    ai_fallback: workflow.ai_fallback ?? undefined,
    enable_self_healing: workflow.enable_self_healing ?? undefined,
    mask_secrets: workflow.mask_secrets ?? false,
    run_sequentially: workflow.run_sequentially ?? undefined,
    sequential_key: workflow.sequential_key ?? undefined,
  };
}

// The backend counts the flag only on a Goal a person owns, so the editor must too.
function goalChangeIsPending(data: CodeBlockNodeData): boolean {
  return data.userOwnedGoal === true && data.goalNeedsRegeneration === true;
}

function pendingGoalChangesOf(nodes: Array<AppNode>): Array<PendingGoalChange> {
  const changes: Array<PendingGoalChange> = [];
  for (const node of nodes) {
    if (
      isWorkflowBlockNode(node) &&
      node.type === "codeBlock" &&
      goalChangeIsPending(node.data)
    ) {
      changes.push({
        label: node.data.label,
        goal: node.data.prompt ?? "",
        previousGoal: node.data.goalBeforeEdit
          ? (node.data.goalBeforeEdit.prompt ?? "")
          : null,
        ...(node.data.codeEditedByHand === true && { codeEditedByHand: true }),
      });
    }
  }
  return changes;
}

function codeBlockHasCode(data: CodeBlockNodeData): boolean {
  return stripPythonComments(data.code ?? "").trim().length > 0;
}

/** What the Goal field changes when its text becomes `value`, shared by the visual editor and the Doc. */
function goalTextEditPatch(
  data: CodeBlockNodeData,
  value: string,
): Partial<CodeBlockNodeData> | null {
  if (value === (data.prompt ?? "")) {
    return null;
  }
  // Typed text arrives in bursts, so what matters is the Goal from before the first one.
  const before = data.goalBeforeEdit ?? {
    prompt: data.prompt,
    userOwnedGoal: data.userOwnedGoal,
    goalNeedsRegeneration: data.goalNeedsRegeneration,
    codeEditedByHand: data.codeEditedByHand,
  };
  if (value === (before.prompt ?? "")) {
    return { ...before, goalBeforeEdit: null };
  }
  const goalChangePending = goalChangeIsPending(data);
  if (value.trim().length > 0) {
    // A first Goal describes the code that is already there; a changed one asks for different code.
    const isFirstGoal =
      (before.prompt ?? "").trim().length === 0 && codeBlockHasCode(data);
    return {
      prompt: value,
      userOwnedGoal: true,
      goalNeedsRegeneration: !isFirstGoal,
      ...(isFirstGoal &&
        data.codeEditedByHand === true && { codeEditedByHand: false }),
      ...(!goalChangePending && { goalBeforeEdit: before }),
    };
  }
  return {
    prompt: value,
    ...(data.userOwnedGoal === true && { userOwnedGoal: false }),
    ...(goalChangePending && { goalNeedsRegeneration: false }),
    goalBeforeEdit: before,
  };
}

function goalChangeUndoPatch(
  data: CodeBlockNodeData,
): Partial<CodeBlockNodeData> | null {
  if (!goalChangeIsPending(data) || !data.goalBeforeEdit) {
    return null;
  }
  return { ...data.goalBeforeEdit, goalBeforeEdit: null };
}

// The person's new Goal describes the code they edited by hand, so neither needs to change.
function keepCodeWithGoalPatch(
  data: CodeBlockNodeData,
): Partial<CodeBlockNodeData> | null {
  if (!goalChangeIsPending(data) || data.codeEditedByHand !== true) {
    return null;
  }
  return {
    goalNeedsRegeneration: false,
    codeEditedByHand: false,
    goalBeforeEdit: null,
  };
}

function codeEditedNoticeIsShown(data: CodeBlockNodeData): boolean {
  return data.codeEditedByHand === true && !goalChangeIsPending(data);
}

// A suggestion is offered only for the exact code and Goal it was written from.
function freshGoalSuggestion(
  data: CodeBlockNodeData,
  suggestion: GoalSuggestion | undefined,
): string | null {
  if (
    !suggestion ||
    !codeEditedNoticeIsShown(data) ||
    suggestion.forCode !== data.code ||
    suggestion.forGoal !== (data.prompt ?? "")
  ) {
    return null;
  }
  return suggestion.goal;
}

function codeEditedBlocksOf(
  nodes: Array<AppNode>,
  suggestions: Record<string, GoalSuggestion>,
): Array<CodeEditedBlock> {
  const blocks: Array<CodeEditedBlock> = [];
  for (const node of nodes) {
    if (
      isWorkflowBlockNode(node) &&
      node.type === "codeBlock" &&
      node.data.editable &&
      codeEditedNoticeIsShown(node.data)
    ) {
      blocks.push({
        label: node.data.label,
        goal: node.data.prompt ?? "",
        suggestedGoal: freshGoalSuggestion(
          node.data,
          suggestions[node.data.label],
        ),
      });
    }
  }
  return blocks;
}

function acceptGoalSuggestionPatch(
  data: CodeBlockNodeData,
  suggestion: GoalSuggestion | undefined,
): Partial<CodeBlockNodeData> | null {
  const goal = freshGoalSuggestion(data, suggestion);
  if (goal === null) {
    return null;
  }
  return {
    prompt: goal,
    userOwnedGoal: true,
    goalNeedsRegeneration: false,
    codeEditedByHand: false,
    goalBeforeEdit: null,
  };
}

// The undo record is editor-only, so a graph rebuilt from saved form drops it; keep it on a block
// that still holds the same unapplied Goal.
function withGoalUndoRecordsFrom(
  previous: Array<AppNode>,
  next: Array<AppNode>,
): Array<AppNode> {
  const records = new Map<string, CodeBlockNodeData>();
  for (const node of previous) {
    if (
      isWorkflowBlockNode(node) &&
      node.type === "codeBlock" &&
      node.data.goalBeforeEdit
    ) {
      records.set(node.data.label, node.data);
    }
  }
  if (records.size === 0) {
    return next;
  }
  return next.map((node) => {
    if (!isWorkflowBlockNode(node) || node.type !== "codeBlock") {
      return node;
    }
    const before = records.get(node.data.label);
    if (
      !before ||
      !goalChangeIsPending(node.data) ||
      node.data.prompt !== before.prompt
    ) {
      return node;
    }
    return {
      ...node,
      data: { ...node.data, goalBeforeEdit: before.goalBeforeEdit },
    };
  });
}

function pendingGoalErrors(nodes: Array<AppNode>): Array<string> {
  return pendingGoalChangesOf(nodes).map(
    ({ label }) =>
      `${label}: its new Goal isn't applied yet. Apply it or undo the change before saving.`,
  );
}

// A block run saves the whole workflow first, so a pending Goal on any block stops it; every other
// error stops only the block it names.
function blockRunErrors(
  nodes: Array<AppNode>,
  blockLabel: string,
  activeOrgId: ActiveOrgId | undefined,
  integrationUpdatesEnabled: boolean,
): Array<string> {
  const pendingGoals = new Set(pendingGoalErrors(nodes));
  return getWorkflowErrors(
    nodes,
    activeOrgId,
    integrationUpdatesEnabled,
  ).filter(
    (error) => error.startsWith(`${blockLabel}:`) || pendingGoals.has(error),
  );
}

// activeOrgId picks that org's cached app catalog for app action checks; without it they check ids only.
function getWorkflowErrors(
  nodes: Array<AppNode>,
  activeOrgId: ActiveOrgId | undefined,
  integrationUpdatesEnabled: boolean,
): Array<string> {
  const errors: Array<string> = [...pendingGoalErrors(nodes)];

  const workflowBlockNodes = nodes.filter(isWorkflowBlockNode);
  if (
    workflowBlockNodes.length > 0 &&
    workflowBlockNodes[0]!.type === "validation"
  ) {
    const label = workflowBlockNodes[0]!.data.label;
    errors.push(
      `${label}: Validation block can't be the first block in a workflow.`,
    );
  }

  const actionNodes = nodes.filter(isActionNode);
  actionNodes.forEach((node) => {
    if (node.data.navigationGoal.length === 0) {
      errors.push(`${node.data.label}: Action Instruction is required.`);
    }
    errors.push(
      ...validateErrorCodeMapping(node.data.label, node.data.errorCodeMapping),
    );
  });

  // check loop node parameters
  const loopNodes: Array<LoopNode> = nodes.filter(isLoopNode);
  const emptyForEachLoops = loopNodes.filter(
    (node: LoopNode) =>
      node.data.loopKind === "for_each" &&
      node.data.loopVariableReference === "",
  );
  if (emptyForEachLoops.length > 0) {
    emptyForEachLoops.forEach((node) => {
      errors.push(`${node.data.label}: Loop value is required.`);
    });
  }
  const whileLoopsMissingCondition = loopNodes.filter(
    (node: LoopNode) =>
      node.data.loopKind === "while" &&
      node.data.whileConditionExpression.trim() === "",
  );
  if (whileLoopsMissingCondition.length > 0) {
    whileLoopsMissingCondition.forEach((node) => {
      errors.push(`${node.data.label}: While loop condition is required.`);
    });
  }

  // check task node json fields
  const taskNodes = nodes.filter(isTaskNode);
  taskNodes.forEach((node) => {
    errors.push(
      ...validateErrorCodeMapping(node.data.label, node.data.errorCodeMapping),
    );
    // Validate Task data schema JSON when enabled (value different from "null")
    if (node.data.dataSchema && node.data.dataSchema !== "null") {
      const result = TSON.parse(node.data.dataSchema);

      if (!result.success) {
        errors.push(
          `${node.data.label}: Data schema has invalid templated JSON: ${getJsonParseErrorDetail(
            node.data.dataSchema,
            result.error ?? "Parse error",
          )}`,
        );
      }
    }
  });

  const validationNodes = nodes.filter(isValidationNode);
  validationNodes.forEach((node) => {
    errors.push(
      ...validateErrorCodeMapping(node.data.label, node.data.errorCodeMapping),
    );
    if (
      node.data.completeCriterion.length === 0 &&
      node.data.terminateCriterion.length === 0
    ) {
      errors.push(
        `${node.data.label}: At least one of completion or termination criteria must be provided`,
      );
    }
  });

  const interactionNodes = nodes.filter(isHumanInteractionNode);
  interactionNodes.forEach((node) => {
    if (node.data.recipients.trim().length === 0) {
      errors.push(`${node.data.label}: Recipients is required.`);
    }
  });

  const navigationNodes = nodes.filter(isNavigationNode);
  navigationNodes.forEach((node) => {
    // V2 mode uses prompt, V1 mode uses navigationGoal
    if (node.data.engine === RunEngine.SkyvernV2) {
      if (!node.data.prompt || node.data.prompt.length === 0) {
        errors.push(`${node.data.label}: Prompt is required.`);
      }
    } else {
      if (!node.data.navigationGoal || node.data.navigationGoal.length === 0) {
        errors.push(`${node.data.label}: Prompt is required.`);
      }
    }
    errors.push(
      ...validateErrorCodeMapping(node.data.label, node.data.errorCodeMapping),
    );
  });

  const loginNodes = nodes.filter(isLoginNode);
  loginNodes.forEach((node) => {
    errors.push(
      ...validateErrorCodeMapping(node.data.label, node.data.errorCodeMapping),
    );
  });

  const fileDownloadNodes = nodes.filter(isFileDownloadNode);
  fileDownloadNodes.forEach((node) => {
    errors.push(
      ...validateErrorCodeMapping(node.data.label, node.data.errorCodeMapping),
    );
  });

  const codeBlockNodes = nodes.filter((node) => node.type === "codeBlock");
  const workflowStartNode = nodes
    .filter(isStartNode)
    .find((node) => isWorkflowStartNodeData(node.data));
  const workflowErrorCodeMapping =
    workflowStartNode && isWorkflowStartNodeData(workflowStartNode.data)
      ? workflowStartNode.data.errorCodeMapping
      : null;
  codeBlockNodes.forEach((node) => {
    const errorCodeMapping = node.data.errorCodeMapping || "null";
    errors.push(...validateErrorCodeMapping(node.data.label, errorCodeMapping));

    let blockErrorCodeMapping: Record<string, string> | null = null;
    try {
      const parsed = JSON.parse(errorCodeMapping) as unknown;
      if (
        parsed !== null &&
        typeof parsed === "object" &&
        !Array.isArray(parsed)
      ) {
        blockErrorCodeMapping = parsed as Record<string, string>;
      }
    } catch {
      // Mapping validation above owns JSON parse errors.
    }
    const effectiveErrorCodeMapping = {
      ...(workflowErrorCodeMapping ?? {}),
      ...(blockErrorCodeMapping ?? {}),
    };
    const diagnostics = analyzeCodeBlockErrorCodes(
      node.data.code,
      Object.keys(effectiveErrorCodeMapping).length > 0
        ? effectiveErrorCodeMapping
        : null,
    );
    diagnostics.raisedButUndeclared.forEach(({ code, lines }) => {
      errors.push(
        `${node.data.label}: ErrorCode ${code} raised on ${
          lines.length === 1 ? "line" : "lines"
        } ${lines.join(", ")} is not declared.`,
      );
    });
    if (diagnostics.malformedLines.length > 0) {
      errors.push(
        `${node.data.label}: Invalid ErrorCode use on ${
          diagnostics.malformedLines.length === 1 ? "line" : "lines"
        } ${diagnostics.malformedLines.join(", ")}.`,
      );
    }
  });

  const conditionalNodes = nodes.filter((node) => node.type === "conditional");
  conditionalNodes.forEach((node) => {
    const branches = (node as ConditionalNode).data.branches ?? [];
    branches.forEach((branch, index) => {
      if (branch.is_default) {
        return;
      }
      const expression = branch.criteria?.expression ?? "";
      if (!expression.trim()) {
        errors.push(
          `${(node as ConditionalNode).data.label}: Expression is required for branch ${index + 1}.`,
        );
      }
    });
  });

  const extractionNodes = nodes.filter(isExtractionNode);
  extractionNodes.forEach((node) => {
    if (node.data.dataExtractionGoal.length === 0) {
      errors.push(`${node.data.label}: Data extraction goal is required.`);
    }
    // Validate Extraction data schema JSON when enabled (value different from "null")
    if (node.data.dataSchema && node.data.dataSchema !== "null") {
      const result = TSON.parse(node.data.dataSchema);

      if (!result.success) {
        errors.push(
          `${node.data.label}: Data schema has invalid templated JSON: ${getJsonParseErrorDetail(
            node.data.dataSchema,
            result.error ?? "Parse error",
          )}`,
        );
      }
    }
  });

  const textPromptNodes = nodes.filter(isTextPromptNode);
  textPromptNodes.forEach((node) => {
    try {
      JSON.parse(node.data.jsonSchema);
    } catch (error) {
      errors.push(
        `${node.data.label}: Data schema is not valid JSON: ${getJsonParseErrorDetail(
          node.data.jsonSchema,
          error,
        )}`,
      );
    }
  });

  const pdfParserNodes = nodes.filter(isPdfParserNode);
  pdfParserNodes.forEach((node) => {
    try {
      JSON.parse(node.data.jsonSchema);
    } catch (error) {
      errors.push(
        `${node.data.label}: Data schema is not valid JSON: ${getJsonParseErrorDetail(
          node.data.jsonSchema,
          error,
        )}`,
      );
    }
  });

  const fileParserNodes = nodes.filter(isFileParserNode);
  fileParserNodes.forEach((node) => {
    try {
      JSON.parse(node.data.jsonSchema);
    } catch (error) {
      errors.push(
        `${node.data.label}: Data schema is not valid JSON: ${getJsonParseErrorDetail(
          node.data.jsonSchema,
          error,
        )}`,
      );
    }
  });

  nodes.filter(isComputerUseNode).forEach((node) => {
    if (node.data.navigationGoal.trim().length === 0) {
      errors.push(`${node.data.label}: Prompt is required.`);
    }
  });

  nodes.filter(isAgentStepNode).forEach((node) => {
    if (node.data.prompt.trim().length === 0) {
      errors.push(`${node.data.label}: Prompt is required.`);
    }
    errors.push(
      ...validateErrorCodeMapping(
        node.data.label,
        node.data.errorCodeMapping ?? "null",
      ),
    );
    if (node.data.tools.length === 0) {
      errors.push(`${node.data.label}: Choose at least one tool.`);
    }
    let dataSchema: unknown;
    try {
      dataSchema = JSON.parse(node.data.dataSchema);
    } catch (error) {
      errors.push(
        `${node.data.label}: Data schema is not valid JSON: ${getJsonParseErrorDetail(
          node.data.dataSchema,
          error,
        )}`,
      );
      return;
    }
    if (
      typeof dataSchema !== "object" ||
      dataSchema === null ||
      (dataSchema as { type?: unknown }).type !== "object"
    ) {
      errors.push(
        `${node.data.label}: Data schema must describe an object ("type": "object").`,
      );
    }
  });

  nodes.filter(isTerminateNode).forEach((node) => {
    if (node.data.reason.trim() === "") {
      errors.push(`${node.data.label}: Reason is required.`);
    }
    const errorCode = node.data.errorCode.trim();
    const hasJinjaOpener = /\{[{%#]/.test(errorCode);
    if (!hasJinjaOpener && Array.from(errorCode).length > 128) {
      errors.push(
        `${node.data.label}: Error Code must be at most 128 characters.`,
      );
    }
    if (/\p{C}/u.test(errorCode)) {
      errors.push(
        `${node.data.label}: Error Code must not contain Unicode category-C characters.`,
      );
    } else if (
      errorCode &&
      !hasJinjaOpener &&
      !/^[A-Za-z0-9_.:-]+$/.test(errorCode)
    ) {
      errors.push(
        `${node.data.label}: Error Code may contain only ASCII letters, digits, underscores, periods, colons, and hyphens.`,
      );
    }
  });

  const waitNodes = nodes.filter(isWaitNode);
  waitNodes.forEach((node) => {
    const waitTimeString = node.data.waitInSeconds.trim();

    const decimalRegex = new RegExp("^\\d+$");
    const isNumber = decimalRegex.test(waitTimeString);

    if (!isNumber) {
      errors.push(`${node.data.label}: Invalid input for wait time.`);
      return;
    }

    // Mirror the backend bounds (InvalidWaitBlockTime rejects <= 0 or
    // > WORKFLOW_WAIT_BLOCK_MAX_SEC) so a save fails fast instead of passing
    // validation and then erroring at run time.
    const waitSeconds = Number(waitTimeString);
    if (waitSeconds < 1 || waitSeconds > WORKFLOW_WAIT_BLOCK_MAX_SEC) {
      errors.push(
        `${node.data.label}: Wait time must be between 1 and ${WORKFLOW_WAIT_BLOCK_MAX_SEC} seconds.`,
      );
    }
  });

  nodes.forEach((node) => {
    if (node.type !== "web_search") return;
    if (!node.data.query.trim()) {
      errors.push(`${node.data.label}: Search query is required.`);
    }
    if (
      !Number.isInteger(node.data.numResults) ||
      node.data.numResults < 1 ||
      node.data.numResults > 100
    ) {
      errors.push(
        `${node.data.label}: Maximum results must be an integer between 1 and 100.`,
      );
    }
    errors.push(
      ...validateErrorCodeMapping(node.data.label, node.data.errorCodeMapping),
    );
    if (node.data.jsonSchema !== "null") {
      const result = validateJson(node.data.jsonSchema);
      if (!result.valid) {
        errors.push(`${node.data.label}: Data schema - ${result.message}`);
      }
    }
  });

  const httpRequestNodes = nodes.filter(isHttpRequestNode);
  httpRequestNodes.forEach((node) => {
    // Validate URL - required and must be valid format
    const urlValidation = validateUrl(node.data.url);
    if (!urlValidation.valid) {
      errors.push(`${node.data.label}: ${urlValidation.message}`);
    }

    // Validate JSON fields - optional but must be valid if provided
    const jsonFields = [
      { value: node.data.headers, name: "Headers" },
      { value: node.data.body, name: "Body" },
      { value: node.data.files, name: "Files" },
    ];
    jsonFields.forEach(({ value, name }) => {
      const result = validateJson(value);
      if (!result.valid && result.message) {
        errors.push(`${node.data.label}: ${name} - ${result.message}`);
      }
    });
  });

  const workflowTriggerNodes = nodes.filter(isWorkflowTriggerNode);
  workflowTriggerNodes.forEach((node) => {
    if (!node.data.workflowPermanentId.trim()) {
      errors.push(`${node.data.label}: Workflow Permanent ID is required.`);
    }
    const payloadResult = validateJson(node.data.payload);
    if (!payloadResult.valid && payloadResult.message) {
      errors.push(`${node.data.label}: Payload - ${payloadResult.message}`);
    }
  });

  nodes
    .filter(isGoogleSheetsReadNode)
    .forEach((node) => errors.push(...validateGoogleSheetsReadNode(node)));
  nodes
    .filter(isPowerBIQueryNode)
    .forEach((node) => errors.push(...validatePowerBIQueryNode(node)));

  nodes
    .filter(isEmailInboxNode)
    .forEach((node) => errors.push(...validateEmailInboxNode(node)));

  nodes
    .filter(isGoogleSheetsWriteNode)
    .forEach((node) => errors.push(...validateGoogleSheetsWriteNode(node)));

  const integrationCatalog =
    activeOrgId === undefined
      ? undefined
      : appQueryClient.getQueryData<IntegrationCatalogEntryWithActions[]>(
          integrationCatalogQueryOptions(null, activeOrgId).queryKey,
        );
  nodes
    .filter(isIntegrationActionNode)
    .forEach((node) =>
      errors.push(
        ...validateIntegrationActionNode(
          node,
          integrationCatalog,
          knownAccountBackends(),
          integrationUpdatesEnabled,
        ),
      ),
    );

  nodes
    .filter(isPdfFillNode)
    .forEach((node) => errors.push(...validatePdfFillNode(node)));

  nodes
    .filter(isSplitPdfNode)
    .forEach((node) => errors.push(...validateSplitPdfNode(node)));

  return errors;
}

function getLabelForWorkflowParameterType(type: WorkflowParameterValueType) {
  if (type === WorkflowParameterValueType.String) {
    return "string";
  }
  if (type === WorkflowParameterValueType.Float) {
    return "float";
  }
  if (type === WorkflowParameterValueType.Integer) {
    return "integer";
  }
  if (type === WorkflowParameterValueType.Boolean) {
    return "boolean";
  }
  if (type === WorkflowParameterValueType.FileURL) {
    return "file_url";
  }
  if (type === WorkflowParameterValueType.JSON) {
    return "json";
  }
  if (type === WorkflowParameterValueType.CredentialId) {
    return "credential";
  }
  return type;
}

/**
 * Check if a node is inside a for loop block
 * @param nodes - Array of all nodes in the workflow
 * @param nodeId - ID of the node to check
 * @returns true if the node is inside a for loop block, false otherwise
 */
function isNodeInsideForLoop(nodes: Array<AppNode>, nodeId: string): boolean {
  const currentNode = nodes.find((n) => n.id === nodeId);
  if (!currentNode) {
    return false;
  }
  let current: AppNode | undefined = currentNode;
  while (current?.parentId) {
    const parent = nodes.find((n) => n.id === current!.parentId);
    if (parent?.type === "loop") return true;
    current = parent;
  }
  return false;
}

function getParentLoopSkipsOnFail(
  nodes: Array<AppNode>,
  nodeId: string,
): boolean {
  const currentNode = nodes.find((n) => n.id === nodeId);
  if (!currentNode) return false;
  let current: AppNode | undefined = currentNode;
  while (current?.parentId) {
    const parent = nodes.find((n) => n.id === current!.parentId);
    if (parent?.type === "loop") {
      const data = parent.data as { nextLoopOnFailure?: boolean };
      return data.nextLoopOnFailure === true;
    }
    current = parent;
  }
  return false;
}

function buildWorkflowSaveData({
  nodes,
  edges,
  parameters,
  parameterBaseline,
  title,
  description,
  workflow,
}: {
  nodes: Array<AppNode>;
  edges: Array<Edge>;
  parameters: ParametersState;
  parameterBaseline: Array<Parameter>;
  title: string;
  description: string | null;
  workflow: WorkflowApiResponse;
}): WorkflowSaveData {
  const { blocks, version } = upgradeWorkflowDefinitionToVersionTwo(
    keepUneditedBlockFields(getWorkflowBlocks(nodes, edges), workflow),
    workflow.workflow_definition.version,
  );
  return {
    parameters: [
      ...convertEchoParameters(parameterBaseline),
      ...convertToParametersYAML(parameters),
    ],
    blocks,
    workflowDefinitionVersion: version,
    title,
    description,
    settings: getWorkflowSettings(nodes),
    workflow,
  };
}

export {
  blockEngineForWorkflow,
  workflowEffectiveDefaultEngine,
  blockDeleteTarget,
  buildWorkflowSaveData,
  containsJinjaReference,
  convert,
  convertEchoParameters,
  descendants,
  convertToNode,
  createNode,
  generateNodeData,
  generateNodeLabel,
  getAffectedBlocks,
  getNestingLevel,
  getAvailableOutputParameterKeys,
  isFirstBrowserTaskBlock,
  isMissingRequiredStartUrl,
  opensPageWithoutUrl,
  startUrlRequiredIds,
  urlMayBeGoogleDrive,
  getBlockNameOfOutputParameterKey,
  getDefaultValueForParameterType,
  getElements,
  getLabelForWorkflowParameterType,
  maxNestingLevel,
  getWorkflowSettings,
  getOrderedChildrenBlocks,
  getOutputParameterKey,
  getLabelOutputParameterKeyCollision,
  getPreviousNodeIds,
  getUniqueLabelForExistingNode,
  getUpdatedNodesAfterLabelUpdateForParameterKeys,
  getUpdatedParametersAfterLabelUpdateForSourceParameterKey,
  getWorkflowBlocks,
  keepUneditedBlockFields,
  goalChangeIsPending,
  goalTextEditPatch,
  goalChangeUndoPatch,
  keepCodeWithGoalPatch,
  codeBlockHasCode,
  codeEditedNoticeIsShown,
  freshGoalSuggestion,
  codeEditedBlocksOf,
  acceptGoalSuggestionPatch,
  blockRunErrors,
  withGoalUndoRecordsFrom,
  pendingGoalChangesOf,
  getWorkflowErrors,
  isNodeInsideForLoop,
  getParentLoopSkipsOnFail,
  isOutputParameterKey,
  layout,
  removeJinjaReferenceFromNodes,
  removeKeyFromNodesParameterKeys,
  replaceJinjaReferenceInNodes,
};

export type { AffectedBlock };

function workflowGraphContent(items: AppNode[], connections: Edge[]) {
  const blocks = getWorkflowBlocks(items, connections);
  const settings = getWorkflowSettings(items);
  try {
    return JSON.stringify(
      buildWorkflowSaveRequest({
        blocks,
        settings,
        workflowDefinitionVersion: 2,
        // Metadata and parameters have their own revision tracking outside the graph.
        workflow: { is_saved_task: false, status: null },
        title: "",
        description: null,
        parameters: [],
      }),
    );
  } catch {
    // Invalid settings must remain editable even when a save cannot serialize them.
    return JSON.stringify({ blocks, settings });
  }
}

// Marker class for the Ember's gold-ring block-highlight flash. Kept off
// React Flow's `.selected` so a normal editor node click (which sets
// `selected` to open the sidebar) doesn't trigger the flash. Must match the
// selector in reactFlowOverrideStyles.css.
const EMBER_BLOCK_HIGHLIGHT_CLASS = "sk-ember-block-highlight";
const EMBER_BLOCK_HIGHLIGHT_MS = 1500;

function setBlockHighlightClass(node: AppNode, on: boolean): AppNode {
  const tokens = (node.className ?? "")
    .split(/\s+/)
    .filter((token) => token && token !== EMBER_BLOCK_HIGHLIGHT_CLASS);
  if (on) tokens.push(EMBER_BLOCK_HIGHLIGHT_CLASS);
  const next = tokens.join(" ") || undefined;
  if ((node.className ?? undefined) === next) return node;
  return { ...node, className: next };
}

function withEditable(nodes: AppNode[], editable: boolean): AppNode[] {
  const differs = (node: AppNode) =>
    "editable" in node.data && node.data.editable !== editable;
  if (!nodes.some(differs)) return nodes;
  return nodes.map((node) =>
    differs(node)
      ? ({ ...node, data: { ...node.data, editable } } as AppNode)
      : node,
  );
}

export function useWorkflowGraphState(
  initialNodes: AppNode[],
  initialEdges: Edge[],
  editable = true,
) {
  const [nodes, setNodeState] = useState(initialNodes);
  const [edges, setEdgeState] = useState(initialEdges);
  // Keep consecutive updates in one event based on the latest graph, before React renders.
  const currentNodes = useRef(nodes);
  const currentEdges = useRef(edges);
  const currentEditable = useRef(editable);
  const updateNodes: Dispatch<SetStateAction<AppNode[]>> = useCallback(
    (value) => {
      // Undo, a recovered save, and a new step bring their own flag.
      const next = withEditable(
        typeof value === "function" ? value(currentNodes.current) : value,
        currentEditable.current,
      );
      currentNodes.current = next;
      setNodeState(next);
    },
    [],
  );
  useLayoutEffect(() => {
    currentEditable.current = editable;
    updateNodes((current) => current);
  }, [editable, updateNodes]);
  const updateEdges: Dispatch<SetStateAction<Edge[]>> = useCallback((value) => {
    const next =
      typeof value === "function" ? value(currentEdges.current) : value;
    currentEdges.current = next;
    setEdgeState(next);
  }, []);
  const setNodes = useCallback(
    (value: SetStateAction<AppNode[]>, fromUser = true) => {
      if (refuseMutationDuringYamlCommit()) return;
      const previous = currentNodes.current;
      const next = typeof value === "function" ? value(previous) : value;
      if (
        workflowGraphContent(previous, currentEdges.current) !==
        workflowGraphContent(next, currentEdges.current)
      ) {
        reconcileYamlDraftAfterGraphChange();
        useWorkflowYamlEditorStore.getState().bumpRevision();
      }
      const workflowId =
        useWorkflowYamlEditorStore.getState().editorOwner?.workflowPermanentId;
      const trackedProposal = workflowId
        ? useWorkflowTitleStore.getState().emberMetadataEdits[workflowId]
        : undefined;
      if (
        fromUser &&
        trackedProposal &&
        !trackedProposal.graphEdited &&
        JSON.stringify(getWorkflowBlocks(previous, currentEdges.current)) !==
          JSON.stringify(getWorkflowBlocks(next, currentEdges.current))
      )
        useWorkflowTitleStore.getState().recordEmberGraphEdit();
      updateNodes(next);
    },
    [updateNodes],
  );
  const setEdges = useCallback(
    (value: SetStateAction<Edge[]>, fromUser = true) => {
      if (refuseMutationDuringYamlCommit()) return;
      const previous = currentEdges.current;
      const next = typeof value === "function" ? value(previous) : value;
      if (
        workflowGraphContent(currentNodes.current, previous) !==
        workflowGraphContent(currentNodes.current, next)
      ) {
        reconcileYamlDraftAfterGraphChange();
        useWorkflowYamlEditorStore.getState().bumpRevision();
      }
      const workflowId =
        useWorkflowYamlEditorStore.getState().editorOwner?.workflowPermanentId;
      const trackedProposal = workflowId
        ? useWorkflowTitleStore.getState().emberMetadataEdits[workflowId]
        : undefined;
      if (
        fromUser &&
        trackedProposal &&
        !trackedProposal.graphEdited &&
        JSON.stringify(getWorkflowBlocks(currentNodes.current, previous)) !==
          JSON.stringify(getWorkflowBlocks(currentNodes.current, next))
      )
        useWorkflowTitleStore.getState().recordEmberGraphEdit();
      updateEdges(next);
    },
    [updateEdges],
  );
  const onNodesChange = useCallback(
    (changes: NodeChange<AppNode>[]) => {
      const allowed = filterWorkflowChanges(changes);
      if (allowed.length === 0) return;
      if (allowed.some(isWorkflowMutation)) {
        setNodes(
          (previous) => applyNodeChanges(allowed, previous),
          allowed.some(
            (change) => change.type === "add" || change.type === "remove",
          ),
        );
      } else {
        updateNodes((previous) => applyNodeChanges(allowed, previous));
      }
    },
    [setNodes, updateNodes],
  );
  const onEdgesChange = useCallback(
    (changes: EdgeChange[]) => {
      const allowed = filterWorkflowChanges(changes);
      if (allowed.length === 0) return;
      const update = allowed.some(isWorkflowMutation) ? setEdges : updateEdges;
      update((previous) => applyEdgeChanges(allowed, previous));
    },
    [setEdges, updateEdges],
  );
  // A highlight is presentation, not an edit, so it bypasses the edit lock a
  // running Ember turn holds.
  const highlightBlock = useCallback(
    (blockLabel: string) => {
      const matches = (node: AppNode) =>
        (node.data as { label?: string } | undefined)?.label === blockLabel;
      updateNodes((prev) =>
        prev.map((node) => setBlockHighlightClass(node, matches(node))),
      );
      // Auto-clear so the gold-ring flash animation re-triggers on the
      // next select instead of the highlight sticking.
      setTimeout(() => {
        updateNodes((prev) =>
          prev.map((node) =>
            matches(node) ? setBlockHighlightClass(node, false) : node,
          ),
        );
      }, EMBER_BLOCK_HIGHLIGHT_MS);
    },
    [updateNodes],
  );
  return {
    nodes,
    edges,
    setNodes,
    setEdges,
    onNodesChange,
    onEdgesChange,
    updateNodes,
    updateEdges,
    highlightBlock,
  };
}
