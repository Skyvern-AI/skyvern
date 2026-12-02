import type {
  ActionsApiResponse,
  DownloadedFileInfo,
  WorkflowRunStatusApiResponseWithWorkflow,
} from "@/api/types";
import { useContext, useMemo } from "react";
import { FileIcon } from "@radix-ui/react-icons";
import { ArtifactDownloadLink } from "@/components/ArtifactDownloadLink";
import { artifactIdFromContentUrl, freshArtifactUrl } from "@/api/artifactUrls";
import { useCredentialGetter } from "@/hooks/useCredentialGetter";
import CloudContext from "@/store/CloudContext";
import {
  classifyUse,
  codeBlockUses,
} from "@/routes/workflows/editor/jinjaReferences";
import type { CodeBlock } from "@/routes/workflows/types/workflowTypes";
import {
  findWorkflowBlockByLabel,
  visitWorkflowBlocks,
} from "@/routes/workflows/workflowBlockUtils";
import { runIsLogicallyFinal } from "@/routes/workflows/workflowRun/runRetryState";
import { isRecord } from "@/util/utils";
import { useWorkflowRunWithWorkflowQuery } from "../hooks/useWorkflowRunWithWorkflowQuery";
import {
  isAction,
  isBlockItem,
  isObserverThought,
  isWorkflowRunBlock,
  type ObserverThought,
  type WorkflowRunBlock,
  type WorkflowRunTimelineItem,
} from "../types/workflowRunTypes";
import {
  filenameForDownloadedFileUrl,
  getBlockDownloadedFileUrls,
  isLegacyS3DownloadUrl,
  isRunDownloadFallbackUrl,
  matchingRunDownloadUrl,
  runDownloadRefresh,
  unexpiredRunDownloadUrl,
} from "./blockDownloadedFiles";
import type { WorkflowRunOverviewActiveElement } from "./WorkflowRunOverview";
import {
  findBlockSurroundingAction,
  findBlockSurroundingThought,
  findLastExecutedBlock,
  findRunningBlock,
  findThoughtsForBlock,
} from "./workflowTimelineUtils";
import {
  CodeBlockParameters,
  type CodeBlockRunUse,
} from "./blockInfo/CodeBlockParameters";
import { BlockDetailConditional } from "./blockDetail/BlockDetailConditional";
import { BlockDetailGeneric } from "./blockDetail/BlockDetailGeneric";
import { BlockDetailHttpRequest } from "./blockDetail/BlockDetailHttpRequest";
import { BlockDetailHumanInteraction } from "./blockDetail/BlockDetailHumanInteraction";
import { BlockDetailTask } from "./blockDetail/BlockDetailTask";
import { BlockDetailThought } from "./blockDetail/BlockDetailThought";
import { BlockDetailWorkflowTrigger } from "./blockDetail/BlockDetailWorkflowTrigger";
import { BlockInspector } from "./blockDetail/BlockInspector";
import { EmptyState } from "./blockDetail/EmptyState";
import { BlockHealPanel } from "./BlockHealPanel";
import {
  BlockDetailHeader,
  BlockDetailHeaderSkeleton,
} from "./blockDetail/shared";

type Props = {
  activeItem: WorkflowRunOverviewActiveElement;
  activeIteration?: number | null;
  timeline: Array<WorkflowRunTimelineItem>;
  timelineReady?: boolean;
  showDownloadedFiles?: boolean;
  workflowRunId: string | undefined;
  onThoughtSelect?: (thought: ObserverThought) => void;
  onViewScreenshot?: (workflowRunBlockId: string) => void;
  // Opens Ember on this run for the given block label; the card offers it only once the run is final.
  onFix?: (blockLabel: string | null) => void;
  // The block the run-level line's headline is actually about, and that
  // headline's exact text. Both must match — the ID alone (a block can fail
  // with different text than the run's own failure_reason) and the text
  // alone (an unrelated block, e.g. an earlier continue_on_failure failure,
  // can coincidentally parse to the same headline) are each insufficient on
  // their own to say "the line already stated this."
  statedFailureBlockId?: string | null;
  statedFailureHeadline?: string | null;
};

function BlockDownloadedFiles({
  block,
  workflowRunId,
}: {
  block: WorkflowRunBlock;
  workflowRunId: string | undefined;
}) {
  const isCloud = useContext(CloudContext);
  const credentialGetter = useCredentialGetter();
  const { data: workflowRun, refetch: refetchRun } =
    useWorkflowRunWithWorkflowQuery({
      workflowRunId,
    });
  const files = useMemo(() => {
    const freshUrls = workflowRun?.downloaded_file_urls ?? [];
    const urls = getBlockDownloadedFileUrls(block.output, freshUrls);
    if (urls.length === 0) {
      return [];
    }
    const originalUrls = getBlockDownloadedFileUrls(block.output, []);
    const storedFiles = new Map<string, DownloadedFileInfo>();
    if (
      isRecord(block.output) &&
      Array.isArray(block.output.downloaded_files)
    ) {
      for (const entry of block.output.downloaded_files as unknown[]) {
        if (isRecord(entry) && typeof entry.url === "string") {
          storedFiles.set(entry.url, {
            url: entry.url,
            filename:
              typeof entry.filename === "string" ? entry.filename : null,
            checksum:
              typeof entry.checksum === "string" ? entry.checksum : null,
            file_size:
              typeof entry.file_size === "number" ? entry.file_size : null,
            modified_at:
              typeof entry.modified_at === "string" ? entry.modified_at : null,
            artifact_id:
              typeof entry.artifact_id === "string" ? entry.artifact_id : null,
          });
        }
      }
    }
    const names = new Map<string, string>();
    if (isRecord(block.output) && Array.isArray(block.output.files)) {
      for (const entry of block.output.files as unknown[]) {
        if (
          isRecord(entry) &&
          typeof entry.url === "string" &&
          typeof entry.filename === "string"
        ) {
          names.set(entry.url, entry.filename);
        }
      }
    }
    const currentFiles = workflowRun?.downloaded_files ?? [];
    const runFiles = new Map(currentFiles.map((file) => [file.url, file]));
    return urls.map((url, index) => {
      const originalUrl = originalUrls[index] ?? url;
      const storedFile = storedFiles.get(originalUrl);
      const file = storedFile ?? runFiles.get(url);
      const fallback = isRunDownloadFallbackUrl(url);
      const legacy = isCloud && isLegacyS3DownloadUrl(url);
      const match =
        fallback || legacy ? matchingRunDownloadUrl(file, currentFiles) : null;
      const matchArtifactId = artifactIdFromContentUrl(match);
      const href = fallback
        ? (unexpiredRunDownloadUrl(match) ?? unexpiredRunDownloadUrl(url))
        : (matchArtifactId &&
            (matchArtifactId.startsWith("a_")
              ? match
              : unexpiredRunDownloadUrl(match))) ||
          url;
      const refreshUrl =
        legacy && match && isRunDownloadFallbackUrl(match)
          ? match
          : (href ?? url);
      return {
        key: originalUrl,
        href,
        filename:
          (href && runFiles.get(href)?.filename) ||
          file?.filename ||
          names.get(originalUrl) ||
          filenameForDownloadedFileUrl(url),
        refreshHref: runDownloadRefresh(refreshUrl, file, refetchRun, (saved) =>
          freshArtifactUrl(
            credentialGetter,
            saved,
            block.workflow_run_block_id,
          ),
        ),
      };
    });
  }, [
    block.output,
    block.workflow_run_block_id,
    workflowRun,
    refetchRun,
    isCloud,
    credentialGetter,
  ]);

  if (files.length === 0) {
    return null;
  }

  return (
    <div className="border-b border-border bg-slate-elevation1 px-3 py-3">
      <div className="mb-2 text-[11px] font-medium uppercase tracking-wide text-muted-foreground dark:text-slate-500">
        Downloaded files
      </div>
      <div className="flex flex-col gap-2">
        {files.map((file) => (
          <div
            key={file.key}
            title={file.href ?? file.filename}
            className="flex items-center gap-2 text-sm"
          >
            <FileIcon className="size-4 shrink-0 text-muted-foreground" />
            {file.href ? (
              <ArtifactDownloadLink
                href={file.href}
                refreshHref={file.refreshHref}
                className="truncate underline underline-offset-4"
              >
                {file.filename}
              </ArtifactDownloadLink>
            ) : file.refreshHref ? (
              <button
                type="button"
                aria-label={`Refresh download for ${file.filename}`}
                className="truncate underline underline-offset-4"
                onClick={(event) => {
                  if (
                    event.ctrlKey ||
                    event.metaKey ||
                    event.shiftKey ||
                    event.altKey
                  ) {
                    return;
                  }
                  void file.refreshHref?.().then((href) => {
                    if (href) {
                      window.location.assign(href);
                    }
                  });
                }}
              >
                {file.filename}
              </button>
            ) : null}
          </div>
        ))}
      </div>
    </div>
  );
}

function latestEarlierRun(
  timeline: Array<WorkflowRunTimelineItem>,
  label: string,
  selected: WorkflowRunBlock,
): WorkflowRunBlock | null {
  const cutoff = new Date(selected.created_at).getTime();
  let latest: WorkflowRunBlock | null = null;
  const stack = [...timeline];
  while (stack.length > 0) {
    const item = stack.pop()!;
    stack.push(...item.children);
    if (
      !isBlockItem(item) ||
      item.block.label !== label ||
      item.block.workflow_run_block_id === selected.workflow_run_block_id
    ) {
      continue;
    }
    const createdAt = new Date(item.block.created_at).getTime();
    if (
      createdAt < cutoff &&
      (!latest || createdAt > new Date(latest.created_at).getTime())
    ) {
      latest = item.block;
    }
  }
  return latest;
}

// Each output is the latest earlier execution's, not the context the code saw: the backend
// merges a bare label's value across loop iterations, which is not rebuilt here.
function codeBlockRunUses(
  block: WorkflowRunBlock,
  definition: CodeBlock,
  workflowRun: WorkflowRunStatusApiResponseWithWorkflow,
  timeline: Array<WorkflowRunTimelineItem>,
): Array<CodeBlockRunUse> {
  const workflowDefinition = workflowRun.workflow.workflow_definition;
  const inputKeys = new Set(
    workflowDefinition.parameters
      .filter((parameter) => parameter.parameter_type !== "output")
      .map((parameter) => parameter.key),
  );
  const blockLabels = new Set<string>();
  visitWorkflowBlocks(workflowDefinition.blocks, (definitionBlock) => {
    blockLabels.add(definitionBlock.label);
  });
  const parameterKeys = (definition.parameters ?? []).map(
    (parameter) => parameter.key,
  );
  return codeBlockUses(parameterKeys, definition.code).map((name) => {
    const kind = classifyUse(name, inputKeys, blockLabels);
    if (kind === "input") {
      return {
        name,
        kind,
        found: name in workflowRun.parameters,
        value: workflowRun.parameters[name],
      };
    }
    if (kind === "neither") {
      return { name, kind, found: false };
    }
    const bareLabel = blockLabels.has(name);
    const upstream = latestEarlierRun(
      timeline,
      bareLabel ? name : name.replace(/_output$/, ""),
      block,
    );
    if (!upstream) {
      return { name, kind, found: false };
    }
    const output = upstream.output;
    return {
      name,
      kind,
      found: true,
      value:
        bareLabel && isRecord(output) && "extracted_information" in output
          ? { ...output, output: output.extracted_information }
          : output,
    };
  });
}

function renderBodyForBlock(
  block: WorkflowRunBlock,
  activeItem: WorkflowRunOverviewActiveElement,
  onThoughtSelect: Props["onThoughtSelect"],
  timeline: Array<WorkflowRunTimelineItem>,
  workflowRun: WorkflowRunStatusApiResponseWithWorkflow | null | undefined,
) {
  const thoughts = findThoughtsForBlock(timeline, block);
  switch (block.block_type) {
    case "task":
    case "task_v2":
    case "action":
    case "navigation":
    case "login":
    case "validation":
    case "extraction":
    case "file_download":
      return (
        <BlockDetailTask
          block={block}
          activeItem={activeItem}
          onThoughtSelect={onThoughtSelect}
          thoughts={thoughts}
        />
      );
    case "conditional":
      return <BlockDetailConditional block={block} />;
    case "http_request":
      return <BlockDetailHttpRequest block={block} />;
    case "workflow_trigger":
      return <BlockDetailWorkflowTrigger block={block} />;
    case "human_interaction":
      return <BlockDetailHumanInteraction block={block} />;
    case "code": {
      const definition =
        workflowRun && block.label
          ? findWorkflowBlockByLabel(
              workflowRun.workflow.workflow_definition.blocks,
              block.label,
            )
          : null;
      if (!workflowRun || definition?.block_type !== "code") {
        return <BlockDetailGeneric block={block} />;
      }
      return (
        <CodeBlockParameters
          key={block.workflow_run_block_id}
          code={definition.code}
          prompt={definition.prompt}
          steps={definition.steps}
          blockStatus={block.status}
          failureReason={block.failure_reason}
          actions={block.actions}
          uses={codeBlockRunUses(block, definition, workflowRun, timeline)}
        />
      );
    }
    default:
      return <BlockDetailGeneric block={block} />;
  }
}

function WorkflowRunBlockDetail({
  activeItem,
  activeIteration = null,
  timeline,
  timelineReady = true,
  showDownloadedFiles = false,
  workflowRunId,
  onThoughtSelect,
  onViewScreenshot,
  onFix,
  statedFailureBlockId = null,
  statedFailureHeadline = null,
}: Props) {
  // activeIteration is a URL hint scoped to a specific selection. In
  // fallback mode (null or "stream") the resolved block may not be the
  // loop the iteration was set for — ignore it to avoid stale labels.
  const effectiveIteration =
    activeItem === null || activeItem === "stream" ? null : activeIteration;
  const { data: workflowRun } = useWorkflowRunWithWorkflowQuery({
    workflowRunId,
  });
  const runFinal = Boolean(workflowRun) && runIsLogicallyFinal(workflowRun!);

  // Cold-start: timeline data hasn't arrived yet. Check data === undefined
  // rather than isLoading because the timeline query is gated on the
  // workflowPermanentId (resolved by useWorkflowRunWithWorkflowQuery), so
  // during the workflow-run fetch the timeline query is `enabled: false`
  // and isLoading reports false even though there's no data to render.
  if (!timelineReady) {
    return (
      <>
        <div>
          <BlockDetailHeaderSkeleton />
        </div>
        <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain">
          <div />
        </div>
      </>
    );
  }

  // Resolve which block (if any) the active selection actually points at and
  // produce the matching body. Thoughts and the empty state are special:
  // they bypass the block header and render only as the body slot.
  let resolvedBlock: WorkflowRunBlock | null = null;
  let selectedAction: ActionsApiResponse | null = null;
  let body: React.ReactNode;

  if (activeItem === null || activeItem === "stream") {
    // "stream" is a live/default selection mode, not a concrete item ID.
    // Resolve it inside the detail panel so polling can move the panel from
    // the currently running block to the final leaf without rewriting the URL.
    const target =
      findRunningBlock(timeline) ?? findLastExecutedBlock(timeline);
    if (target) {
      resolvedBlock = target;
      body = renderBodyForBlock(
        target,
        activeItem,
        onThoughtSelect,
        timeline,
        workflowRun,
      );
    } else {
      body = <EmptyState />;
    }
  } else if (isAction(activeItem)) {
    const parentBlock = findBlockSurroundingAction(
      timeline,
      activeItem.action_id,
    );
    if (parentBlock) {
      resolvedBlock = parentBlock;
      selectedAction = activeItem;
      body = renderBodyForBlock(
        parentBlock,
        activeItem,
        onThoughtSelect,
        timeline,
        workflowRun,
      );
    } else {
      body = <EmptyState />;
    }
  } else if (isObserverThought(activeItem)) {
    resolvedBlock =
      findBlockSurroundingThought(timeline, activeItem.thought_id) ?? null;
    body = <BlockDetailThought thought={activeItem} />;
  } else if (isWorkflowRunBlock(activeItem)) {
    resolvedBlock = activeItem;
    body = renderBodyForBlock(
      activeItem,
      activeItem,
      onThoughtSelect,
      timeline,
      workflowRun,
    );
  } else {
    body = <EmptyState />;
  }

  // The header slot is always present in the DOM; when no block is resolved
  // the slot is just an empty zero-height div.
  return (
    <>
      <div>
        {resolvedBlock && (
          <>
            <BlockDetailHeader
              block={resolvedBlock}
              iterationOverride={effectiveIteration}
              runFinalized={runFinal}
            />
          </>
        )}
      </div>
      <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain">
        <div>
          {resolvedBlock && (
            <BlockInspector
              block={resolvedBlock}
              action={selectedAction}
              onViewScreenshot={
                onViewScreenshot
                  ? () => onViewScreenshot(resolvedBlock.workflow_run_block_id)
                  : undefined
              }
              statedFailureHeadline={
                resolvedBlock.workflow_run_block_id === statedFailureBlockId
                  ? statedFailureHeadline
                  : null
              }
              onFix={
                onFix &&
                runFinal &&
                resolvedBlock.workflow_run_block_id !== statedFailureBlockId &&
                // diagnose_run targets this run; a block from a child run would send the wrong one.
                resolvedBlock.workflow_run_id === workflowRunId
                  ? () => onFix(resolvedBlock!.label)
                  : undefined
              }
            />
          )}
          {resolvedBlock && (
            <BlockHealPanel
              workflowRunId={workflowRunId ?? resolvedBlock.workflow_run_id}
              workflowRunBlockId={resolvedBlock.workflow_run_block_id}
            />
          )}
          {resolvedBlock && showDownloadedFiles && (
            <BlockDownloadedFiles
              block={resolvedBlock}
              workflowRunId={workflowRunId}
            />
          )}
          {body}
        </div>
      </div>
    </>
  );
}

export { WorkflowRunBlockDetail };
