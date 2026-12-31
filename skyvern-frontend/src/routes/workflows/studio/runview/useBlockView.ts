import { useQuery } from "@tanstack/react-query";
import { useMemo } from "react";

import { getWithMintRetry } from "@/api/artifactUrls";
import { getClient } from "@/api/AxiosClient";
import {
  type ArtifactApiResponse,
  ArtifactType,
  type WorkflowRunStatusApiResponseWithWorkflow,
} from "@/api/types";
import { useCredentialGetter } from "@/hooks/useCredentialGetter";
import { integrationCatalogQueryOptions } from "@/hooks/useIntegrationCatalogQuery";
import { statusIsFinalized } from "@/routes/tasks/types";
import { useActiveOrgId } from "@/store/ActiveOrgContext";
import { fileKey, useRunViewStore } from "@/store/RunViewStore";
import { apiPathPrefix } from "@/util/env";
import { lostMailbox } from "@/util/failureCategoryDisplay";
import { isRecord } from "@/util/utils";

import {
  findIntegrationAction,
  type IntegrationCatalogEntryWithActions,
} from "../../editor/nodes/IntegrationActionNode/types";
import { workflowBlockTitle } from "../../editor/nodes/types";
import { humanizeKey } from "../../editor/panels/workflowReviewDiff";
import type {
  WorkflowRunBlock,
  WorkflowRunTimelineItem,
} from "../../types/workflowRunTypes";
import type { WorkflowBlock } from "../../types/workflowTypes";
import { getOrderedRunParameters } from "../../utils";
import { findWorkflowBlockByLabel } from "../../workflowBlockUtils";
import {
  getRunAttempt,
  resolveTimelineItemAttempt,
} from "../../workflowRun/runRetryState";
import {
  findTimelineBlock,
  findTimelineBlockItem,
} from "../../workflowRun/workflowTimelineUtils";
import { calledBlock } from "../agentStepTrail";
import { callName } from "./agentCallWords";
import type { BlockSource, BlockView } from "./blockResult";
import { resolveBlockView, storesInputs } from "./blockViews";
import { filesStayClosed } from "./markedInputs";
import { resolveRunFile } from "./variableRunValue";

type WorkflowRun = WorkflowRunStatusApiResponseWithWorkflow | undefined;

/** The block's settings as this run filled them in, from the artifact that the server keeps of them. */
function useBlockInputs(block: WorkflowRunBlock | null): BlockSource["inputs"] {
  const credentialGetter = useCredentialGetter();
  const blockId = block?.workflow_run_block_id ?? null;
  const finished =
    block?.status != null && statusIsFinalized({ status: block.status });
  const { data: artifacts, isLoading: artifactsLoading } = useQuery<
    Array<ArtifactApiResponse>
  >({
    // The list that the screenshots share can be from before the block finished.
    queryKey: ["workflowRunBlock", blockId, "artifacts", "finished"],
    queryFn: async () => {
      const client = await getClient(credentialGetter);
      return client
        .get(`${apiPathPrefix}/workflow_run_block/${blockId}/artifacts`)
        .then((response) => response.data);
    },
    // A block that acted in the browser shows its actions, not its settings.
    enabled: finished && storesInputs(block) && !block.actions?.length,
    refetchOnWindowFocus: false,
    staleTime: Infinity,
  });
  const artifact = artifacts?.find(
    ({ artifact_type }) => artifact_type === ArtifactType.BlockInputs,
  );
  const { data: inputs, isLoading: inputsLoading } = useQuery({
    queryKey: ["blockInputs", artifact?.artifact_id],
    queryFn: () =>
      getWithMintRetry(
        artifact?.signed_url ?? "",
        artifact?.artifact_id ?? "",
        credentialGetter,
      ),
    enabled: Boolean(artifact?.signed_url),
    refetchOnWindowFocus: false,
    staleTime: Infinity,
  });
  if (artifactsLoading || inputsLoading) return undefined;
  return isRecord(inputs) ? inputs : null;
}

function useActionNames(
  definition: WorkflowBlock | null,
): BlockSource["action"] {
  const credentialGetter = useCredentialGetter();
  const activeOrgId = useActiveOrgId();
  const { data: catalog } = useQuery({
    ...integrationCatalogQueryOptions<IntegrationCatalogEntryWithActions>(
      credentialGetter,
      activeOrgId,
    ),
    enabled: definition?.block_type === "integration_action",
  });
  return useMemo(() => {
    if (definition?.block_type !== "integration_action") return null;
    const { integration_id: app, action_id: action } = definition;
    const found = findIntegrationAction(catalog, app, action);
    return {
      app: found?.entry.name ?? humanizeKey(app),
      name: found?.action.name ?? humanizeKey(action),
    };
  }, [catalog, definition]);
}

function fileThatWasRead(
  block: WorkflowRunBlock,
  definition: WorkflowBlock | null,
  timeline: Array<WorkflowRunTimelineItem>,
  run: WorkflowRun,
): BlockSource["file"] {
  if (!run || !definition || !("file_url" in definition)) return null;
  const { parameters, blocks } = run.workflow.workflow_definition;
  return resolveRunFile(definition.file_url, {
    workflowRunId: run.workflow_run_id,
    workflowId: null,
    workflowPermanentId: null,
    workflowTitle: null,
    browserSessionId: null,
    definitionParameters: parameters,
    definitionBlocks: blocks,
    timeline,
    inputs: getOrderedRunParameters(parameters, run.parameters ?? {}),
    selectedBlock: block,
  });
}

/** The run's own file addresses. They belong to its newest attempt, so they say nothing about an earlier one. */
function runFilesFor(
  item: WorkflowRunTimelineItem | null,
  run: WorkflowRun,
): ReadonlyArray<string> {
  return item &&
    run &&
    resolveTimelineItemAttempt(item, run.attempts ?? []) === getRunAttempt(run)
    ? (run.downloaded_file_urls ?? [])
    : [];
}

/** The call of an Agent step that ran this block. The workflow has no such block, so the call keeps its settings. */
function callThatRan(
  { label, parent_workflow_run_block_id: callerId }: WorkflowRunBlock,
  timeline: Array<WorkflowRunTimelineItem> = [],
) {
  const caller = label && callerId && findTimelineBlock(timeline, callerId);
  return caller
    ? caller.tool_calls?.find((call) => call.label === label)
    : undefined;
}

/** A block's name on the run page. The label of a block that an Agent step called is generated, so its call names it. */
export function nameOf(
  block: WorkflowRunBlock,
  timeline: Array<WorkflowRunTimelineItem> | undefined,
): string {
  const call = callThatRan(block, timeline);
  return call
    ? callName(call)
    : (block.label ?? workflowBlockTitle[block.block_type]);
}

/** The block's settings in the agent. A block of another run, such as a retried one, has none on this page. */
export function definitionOf(
  block: WorkflowRunBlock | null,
  run: WorkflowRun,
  timeline: Array<WorkflowRunTimelineItem> | undefined,
): WorkflowBlock | null {
  if (!block?.label || !run || block.workflow_run_id !== run.workflow_run_id)
    return null;
  return (
    findWorkflowBlockByLabel(
      run.workflow.workflow_definition.blocks,
      block.label,
    ) ?? calledBlock(callThatRan(block, timeline))
  );
}

/** What the selected block read or made. Null while it runs, and for a block without a result. */
export function useBlockView(
  block: WorkflowRunBlock | null,
  timeline: Array<WorkflowRunTimelineItem> | undefined,
  run: WorkflowRun,
): BlockView | null {
  const definition = useMemo(
    () => definitionOf(block, run, timeline),
    [block, run, timeline],
  );
  const inputs = useBlockInputs(block);
  const action = useActionNames(definition);
  const firstFileOpened = useRunViewStore(
    (s) =>
      block !== null &&
      s.openedFiles.includes(fileKey(block.workflow_run_block_id, 0)),
  );
  const hidesValues = filesStayClosed(run) && !firstFileOpened;
  return useMemo(() => {
    if (!block) return null;
    const item = findTimelineBlockItem(
      timeline ?? [],
      block.workflow_run_block_id,
    );
    return resolveBlockView({
      block,
      definition,
      children: item?.children ?? [],
      inputs,
      file: fileThatWasRead(block, definition, timeline ?? [], run),
      action,
      runFileUrls: runFilesFor(item, run),
      parameters: run?.workflow.workflow_definition.parameters ?? [],
      mailboxNeedsReconnect: lostMailbox(run?.failure_category) !== null,
      network: run ?? null,
      hidesValues,
    });
  }, [action, block, definition, hidesValues, inputs, run, timeline]);
}
