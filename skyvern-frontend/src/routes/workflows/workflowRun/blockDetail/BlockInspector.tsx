import {
  ChevronDownIcon,
  ChevronRightIcon,
  ExternalLinkIcon,
  MagnifyingGlassIcon,
} from "@radix-ui/react-icons";
import { useEffect, useMemo, useState } from "react";
import { Link } from "react-router-dom";

import { getReadableActionType, type ActionsApiResponse } from "@/api/types";
import {
  getActionInputValue,
  getActionOutcome,
  isRecorderCallText,
  taskV3CallText,
} from "@/routes/workflows/workflowBlockUtils";
import { BlockMarkdown } from "@/components/AgentMarkdown";
import { CopyButton } from "@/components/CopyButton";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { cn } from "@/util/utils";
import {
  getBlockOutputDisplayValue,
  readGmailSendOutput,
  shouldShowExtractedInformation,
  type WorkflowRunBlock,
} from "../../types/workflowRunTypes";
import { GmailSendOutcome } from "../blockInfo/SendEmailBlockInfo";
import { jsonClipboardText } from "./formatValue";
import { BlockDetailFailure } from "./shared";

type InspectorField = {
  label: string;
  value: unknown;
  // "mono": an identifier or enum token, set like every other id in the pane.
  // "prose": agent-authored text, which is markdown (a Task V3 turn's reasoning is emitted with
  // **bold** headings) and reads as escaped punctuation unless it is rendered as markdown.
  kind?: "json" | "text" | "mono" | "prose";
};

type JsonExplorerProps = {
  value: unknown;
  rootLabel?: string;
};

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function isEmptyValue(value: unknown): boolean {
  if (value === null || value === undefined || value === "") return true;
  if (Array.isArray(value)) return value.length === 0;
  if (isRecord(value)) return Object.keys(value).length === 0;
  return false;
}

function valueMatchesSearch(value: unknown, search: string): boolean {
  if (!search) return true;
  if (Array.isArray(value)) {
    return value.some((child) => valueMatchesSearch(child, search));
  }
  if (isRecord(value)) {
    return Object.entries(value).some(
      ([key, childValue]) =>
        key.toLowerCase().includes(search) ||
        valueMatchesSearch(childValue, search),
    );
  }
  return primitivePreview(value).toLowerCase().includes(search);
}

function nodeOwnTextMatchesSearch(
  label: string,
  value: unknown,
  search: string,
) {
  if (!search) return false;
  if (label.toLowerCase().includes(search)) return true;
  if (Array.isArray(value) || isRecord(value)) return false;
  return primitivePreview(value).toLowerCase().includes(search);
}

function HighlightedText({ text, search }: { text: string; search: string }) {
  if (!search) return <>{text}</>;

  const lowerText = text.toLowerCase();
  const parts: Array<{ text: string; matched: boolean }> = [];
  let cursor = 0;
  let matchIndex = lowerText.indexOf(search, cursor);

  while (matchIndex !== -1) {
    if (matchIndex > cursor) {
      parts.push({ text: text.slice(cursor, matchIndex), matched: false });
    }
    const matchEnd = matchIndex + search.length;
    parts.push({ text: text.slice(matchIndex, matchEnd), matched: true });
    cursor = matchEnd;
    matchIndex = lowerText.indexOf(search, cursor);
  }

  if (cursor < text.length) {
    parts.push({ text: text.slice(cursor), matched: false });
  }

  return (
    <>
      {parts.map((part, index) =>
        part.matched ? (
          <mark
            key={index}
            className="rounded bg-amber-300/20 px-0.5 font-medium text-amber-800 ring-1 ring-amber-200/20 dark:text-amber-100"
          >
            {part.text}
          </mark>
        ) : (
          <span key={index}>{part.text}</span>
        ),
      )}
    </>
  );
}

function FieldValue({ field }: { field: InspectorField }) {
  if (field.kind === "json" || typeof field.value === "object") {
    return <JsonExplorer value={field.value} rootLabel={field.label} />;
  }
  if (field.kind === "mono") {
    return (
      <code className="break-all font-mono text-xs text-foreground">
        {String(field.value)}
      </code>
    );
  }
  if (field.kind === "prose") {
    return (
      <div className="break-words text-sm text-foreground">
        <BlockMarkdown text={String(field.value)} />
      </div>
    );
  }
  return (
    <div className="whitespace-pre-wrap break-words text-sm text-foreground">
      {String(field.value)}
    </div>
  );
}

function FieldList({
  fields,
  emptyText,
}: {
  fields: Array<InspectorField>;
  emptyText: string;
}) {
  if (fields.length === 0) {
    return (
      <div className="text-xs text-muted-foreground dark:text-slate-500">
        {emptyText}
      </div>
    );
  }
  return (
    <div className="space-y-4">
      {fields.map((field) => (
        <div key={field.label} className="space-y-1">
          <div className="text-[11px] font-medium text-muted-foreground dark:text-slate-500">
            {field.label}
          </div>
          <FieldValue field={field} />
        </div>
      ))}
    </div>
  );
}

function primitivePreview(value: unknown): string {
  if (typeof value === "string") return `"${value}"`;
  if (value === null) return "null";
  return String(value);
}

function truncatePreview(value: string, maxLength = 72): string {
  if (value.length <= maxLength) return value;
  return `${value.slice(0, maxLength - 1)}…`;
}

function objectPreview(value: Record<string, unknown>): string {
  const entries = Object.entries(value);
  if (entries.length === 0) return "{}";

  const preview = entries
    .slice(0, 3)
    .map(([key, childValue]) => `${key}: ${compactValuePreview(childValue)}`)
    .join(", ");
  return `{ ${preview}${entries.length > 3 ? ", ..." : ""} }`;
}

function compactValuePreview(value: unknown): string {
  if (Array.isArray(value)) {
    return `${value.length} ${value.length === 1 ? "entry" : "entries"}`;
  }
  if (isRecord(value)) return objectPreview(value);
  return primitivePreview(value);
}

function expandablePreview(value: unknown, childCount: number): string {
  if (Array.isArray(value)) {
    const preview = value
      .slice(0, 3)
      .map((child) => compactValuePreview(child))
      .join(", ");
    return truncatePreview(
      `${childCount} ${childCount === 1 ? "entry" : "entries"}${preview ? ` [${preview}]` : ""}`,
    );
  }

  if (isRecord(value)) {
    if (childCount === 0) return "{}";
    const preview = Object.entries(value)
      .slice(0, 3)
      .map(([key, childValue]) => `${key}: ${compactValuePreview(childValue)}`)
      .join(", ");
    return truncatePreview(`{ ${preview}${childCount > 3 ? ", ..." : ""} }`);
  }

  return compactValuePreview(value);
}

function JsonNode({
  label,
  value,
  path,
  search,
  expanded,
  onToggle,
}: {
  label: string;
  value: unknown;
  path: string;
  search: string;
  expanded: ReadonlySet<string>;
  onToggle: (path: string) => void;
}) {
  const isArray = Array.isArray(value);
  const isObject = isRecord(value);
  const isExpandable = isArray || isObject;
  const children = isArray
    ? value.map((child, index) => [String(index), child] as const)
    : isObject
      ? Object.entries(value)
      : [];
  const hasSearch = search.length > 0;
  const ownMatches = nodeOwnTextMatchesSearch(label, value, search);
  const descendantMatches =
    (isArray || isObject) && valueMatchesSearch(value, search);
  const matches = ownMatches || descendantMatches;
  if (hasSearch && !matches) return null;

  const isOpen = hasSearch || expanded.has(path);
  const childCount = children.length;
  const copyButton = (
    // The path keeps accessible names unique when the same key repeats at
    // different depths (e.g. two "id" fields).
    <CopyButton
      value={() => jsonClipboardText(value)}
      ariaLabel={`Copy ${path === "$" ? label : path.slice(2)}`}
      className="h-4 w-4 shrink-0 text-muted-foreground opacity-0 transition-opacity hover:text-foreground focus-visible:opacity-100 group-hover/jsonnode:opacity-100 [&_svg]:size-3"
    />
  );

  if (!isExpandable) {
    return (
      <div className="group/jsonnode flex min-w-0 items-start gap-1 py-0.5 text-xs">
        <span className="size-3.5 shrink-0" aria-hidden="true" />
        <span className="shrink-0 text-muted-foreground dark:text-slate-500">
          <HighlightedText text={label} search={search} />
        </span>
        <span className="min-w-0 break-words font-mono text-tertiary-foreground">
          <HighlightedText text={primitivePreview(value)} search={search} />
        </span>
        {copyButton}
      </div>
    );
  }

  return (
    <div className="min-w-0 text-xs">
      <div className="group/jsonnode flex min-w-0 items-center gap-1">
        <button
          type="button"
          onClick={() => onToggle(path)}
          className="flex min-w-0 flex-1 cursor-pointer items-center gap-1 rounded py-0.5 text-left outline-none hover:bg-muted/60 focus-visible:ring-1 focus-visible:ring-foreground/40"
        >
          {isOpen ? (
            <ChevronDownIcon className="size-3.5 shrink-0 text-muted-foreground dark:text-slate-500" />
          ) : (
            <ChevronRightIcon className="size-3.5 shrink-0 text-muted-foreground dark:text-slate-500" />
          )}
          <span className="shrink-0 text-muted-foreground">
            <HighlightedText text={label} search={search} />
          </span>
          {!isOpen && (
            <span className="min-w-0 truncate font-mono text-tertiary-foreground">
              {expandablePreview(value, childCount)}
            </span>
          )}
        </button>
        {copyButton}
      </div>
      {isOpen && (
        <div className="ml-4 border-l border-border pl-3">
          {children.map(([childKey, childValue]) => (
            <JsonNode
              key={`${path}.${childKey}`}
              label={isArray ? `[${childKey}]` : childKey}
              value={childValue}
              path={`${path}.${childKey}`}
              search={search}
              expanded={expanded}
              onToggle={onToggle}
            />
          ))}
        </div>
      )}
    </div>
  );
}

function JsonExplorer({ value, rootLabel = "value" }: JsonExplorerProps) {
  const [search, setSearch] = useState("");
  // The field is behind a corner toggle, like the code block's find: a view
  // with n explorers would otherwise stack n search inputs.
  const [searchOpen, setSearchOpen] = useState(false);
  const [expanded, setExpanded] = useState<Set<string>>(() => new Set(["$"]));
  const normalizedSearch = search.trim().toLowerCase();
  const rootIsExpandable = Array.isArray(value) || isRecord(value);

  function toggle(path: string) {
    setExpanded((prev) => {
      const next = new Set(prev);
      if (next.has(path)) {
        next.delete(path);
      } else {
        next.add(path);
      }
      return next;
    });
  }

  return (
    <div className="relative space-y-2 rounded bg-slate-elevation1 p-2">
      {rootIsExpandable && (
        <Button
          size="icon"
          variant="ghost"
          aria-label="Search JSON"
          aria-pressed={searchOpen}
          className="absolute right-2 top-2 z-10 h-7 w-7 bg-slate-elevation3/80 text-muted-foreground backdrop-blur hover:bg-slate-elevation4 hover:text-foreground"
          onClick={() => {
            setSearchOpen((open) => !open);
            if (searchOpen) {
              setSearch("");
            }
          }}
        >
          <MagnifyingGlassIcon />
        </Button>
      )}
      {rootIsExpandable && searchOpen && (
        <Input
          autoFocus
          value={search}
          onChange={(event) => setSearch(event.target.value)}
          placeholder="Search JSON"
          className="h-7 border-border bg-slate-elevation2 pr-9 text-xs"
        />
      )}
      {/* The search toggle floats over this box's top-right corner; the right
          padding keeps each row's copy button from sitting under it. */}
      <div
        className={cn(
          "max-h-80 overflow-auto rounded bg-slate-elevation2 p-2",
          rootIsExpandable && "pr-9",
        )}
      >
        <JsonNode
          label={rootLabel}
          value={value}
          path="$"
          search={normalizedSearch}
          expanded={expanded}
          onToggle={toggle}
        />
      </div>
    </div>
  );
}

function pushField(
  fields: Array<InspectorField>,
  label: string,
  value: unknown,
  kind?: InspectorField["kind"],
) {
  if (isEmptyValue(value)) return;
  fields.push({ label, value, kind });
}

function getInputFields(
  block: WorkflowRunBlock,
  action?: ActionsApiResponse | null,
): Array<InspectorField> {
  const fields: Array<InspectorField> = [];
  // Block-level config (Navigation goal, Prompt, ...) doesn't change per
  // action, so it stays visible instead of being fully replaced by the
  // selected action's own input.
  if (action) {
    pushField(fields, "Input", getActionInputValue(action));
  }
  pushField(fields, "Description", block.description);
  pushField(fields, "Prompt", block.prompt);
  pushField(fields, "URL", block.url);
  pushField(fields, "Navigation goal", block.navigation_goal);
  pushField(fields, "Extraction goal", block.data_extraction_goal);
  pushField(fields, "Data schema", block.data_schema, "json");
  pushField(fields, "Complete criterion", block.complete_criterion);
  pushField(fields, "Terminate criterion", block.terminate_criterion);
  pushField(fields, "Loop values", block.loop_values, "json");
  pushField(fields, "Instructions", block.instructions);
  pushField(fields, "Subject", block.subject);
  pushField(fields, "Recipients", block.recipients, "json");
  pushField(fields, "Body", block.body);
  pushField(fields, "Wait seconds", block.wait_sec);
  pushField(fields, "HTTP method", block.method, "mono");
  pushField(fields, "Headers", block.headers, "json");
  pushField(fields, "Request body", block.request_body, "json");
  pushField(fields, "Continue on failure", block.continue_on_failure);
  return fields;
}

function getOutputValue(block: WorkflowRunBlock): unknown {
  return getBlockOutputDisplayValue(block);
}

function getSummaryFields(block: WorkflowRunBlock): Array<InspectorField> {
  const fields: Array<InspectorField> = [];
  pushField(fields, "Task ID", block.task_id, "mono");
  pushField(fields, "Engine", block.engine, "mono");
  return fields;
}

function getActionSummaryFields(
  action: ActionsApiResponse,
): Array<InspectorField> {
  const fields: Array<InspectorField> = [];
  pushField(fields, "Type", getReadableActionType(action.action_type));
  pushField(fields, "Status", action.status, "mono");
  pushField(
    fields,
    "Confidence",
    action.confidence_float != null
      ? `${Math.round(action.confidence_float * 100)}%`
      : null,
  );
  pushField(fields, "Reasoning", action.reasoning, "prose");
  pushField(fields, "Intention", action.intention, "prose");
  // A hover title is unreachable by keyboard and easy to miss; this panel is its stable home.
  if (isRecorderCallText(action.description)) {
    pushField(fields, "Recorded call", action.description);
  }
  pushField(fields, "Tool call", taskV3CallText(action.description), "mono");
  return fields;
}

function isSameStepInstance(
  previousAction: ActionsApiResponse | null,
  action: ActionsApiResponse,
): boolean {
  if (!previousAction) return false;
  if (previousAction.step_id && action.step_id) {
    return previousAction.step_id === action.step_id;
  }
  if (
    previousAction.step_order == null ||
    action.step_order == null ||
    previousAction.step_order !== action.step_order
  ) {
    return false;
  }
  if (previousAction.action_order != null && action.action_order != null) {
    return action.action_order > previousAction.action_order;
  }
  return true;
}

function getActionStepIndex(
  actions: Array<ActionsApiResponse> | null,
  selectedAction: ActionsApiResponse,
): number | null {
  const selectedStepOrder = selectedAction.step_order;
  if (selectedStepOrder == null) return null;

  const selectedActionIndex =
    actions?.findIndex(
      (action) => action.action_id === selectedAction.action_id,
    ) ?? -1;
  if (!actions || selectedActionIndex === -1) {
    return selectedStepOrder;
  }

  const seenStepOrders = new Set<number>();
  const previousActionByStepOrder = new Map<number, ActionsApiResponse>();
  let retryOffset = 0;

  for (let index = 0; index <= selectedActionIndex; index += 1) {
    const action = actions[index];
    if (
      !action ||
      action.step_order == null ||
      action.step_order > selectedStepOrder
    ) {
      continue;
    }

    const previousAction =
      previousActionByStepOrder.get(action.step_order) ?? null;
    if (!isSameStepInstance(previousAction, action)) {
      if (seenStepOrders.has(action.step_order)) {
        retryOffset += 1;
      } else {
        seenStepOrders.add(action.step_order);
      }
    }
    previousActionByStepOrder.set(action.step_order, action);
  }

  return selectedStepOrder + retryOffset;
}

function getDiagnosticsPath(
  taskId: string,
  action?: ActionsApiResponse | null,
  stepIndex?: number | null,
): string {
  const searchParams = new URLSearchParams();
  if (action?.step_id) {
    searchParams.set("step_id", action.step_id);
  }

  if (stepIndex != null) {
    searchParams.set("step", String(stepIndex));
  } else if (action?.step_order != null) {
    searchParams.set("step", String(action.step_order));
  }

  const query = searchParams.toString();
  return query
    ? `/tasks/${taskId}/diagnostics?${query}`
    : `/tasks/${taskId}/diagnostics`;
}

function BlockInspector({
  block,
  action,
  onViewScreenshot,
  onFix,
  statedFailureHeadline = null,
  wrapTabs = false,
}: {
  block: WorkflowRunBlock;
  action?: ActionsApiResponse | null;
  onViewScreenshot?: () => void;
  onFix?: () => void;
  statedFailureHeadline?: string | null;
  // Narrow hosts (the Doc) let the tab row wrap; the run page keeps its single row.
  wrapTabs?: boolean;
}) {
  const inputFields = useMemo(
    () => getInputFields(block, action),
    [action, block],
  );
  const summaryFields = useMemo(
    () => (action ? getActionSummaryFields(action) : getSummaryFields(block)),
    [action, block],
  );
  const showsExtractedInformation =
    !action && shouldShowExtractedInformation(block);
  const outputValue = action ? getActionOutcome(action) : getOutputValue(block);
  const hasOutput = showsExtractedInformation || !isEmptyValue(outputValue);
  const outputRootLabel = showsExtractedInformation
    ? "extracted_information"
    : action
      ? "response"
      : "output";
  const outputTabLabel = showsExtractedInformation
    ? "Extracted Information"
    : "Outputs";
  const gmailSendOutput = action ? null : readGmailSendOutput(block.output);
  // A failed block/action opens on Summary so its failure reason (the only
  // place it now renders) is visible without hunting through tabs. A Gmail
  // send opens there too: Summary is where its outcome is stated.
  const defaultTab =
    block.failure_reason || gmailSendOutput
      ? "summary"
      : hasOutput
        ? "outputs"
        : "summary";
  const [activeTab, setActiveTab] = useState(defaultTab);
  const diagnosticsTaskId = action?.task_id ?? block.task_id;
  const diagnosticsStepIndex = action
    ? getActionStepIndex(block.actions, action)
    : null;
  // The selected tab is a solid fill: elevation4-on-elevation2 read as
  // unselected and this strip drew ~1.7k dead re-clicks a month.
  const triggerClassName =
    "rounded px-2.5 py-1 text-xs font-medium text-muted-foreground transition-colors hover:bg-muted hover:text-foreground dark:hover:bg-white/5 dark:hover:text-slate-200 data-[state=active]:bg-foreground data-[state=active]:text-background";

  useEffect(() => {
    setActiveTab(defaultTab);
  }, [block.workflow_run_block_id, action?.action_id, defaultTab]);

  return (
    <div className="border-b border-border bg-slate-elevation1 px-3 py-3">
      <Tabs
        value={activeTab}
        onValueChange={setActiveTab}
        className="space-y-3"
      >
        <TabsList
          className={cn(
            "h-8 gap-0.5 rounded-md bg-slate-elevation2 p-0.5",
            wrapTabs && "h-auto min-h-8 max-w-full flex-wrap justify-start",
          )}
        >
          <TabsTrigger className={triggerClassName} value="summary">
            Summary
          </TabsTrigger>
          <TabsTrigger className={triggerClassName} value="inputs">
            Inputs
          </TabsTrigger>
          <TabsTrigger
            className={cn(
              triggerClassName,
              !hasOutput && "cursor-not-allowed opacity-50",
            )}
            disabled={!hasOutput}
            value="outputs"
          >
            {outputTabLabel}
          </TabsTrigger>
          {diagnosticsTaskId && (
            <Link
              to={getDiagnosticsPath(
                diagnosticsTaskId,
                action,
                diagnosticsStepIndex,
              )}
              title="Open diagnostics in a new tab"
              target="_blank"
              rel="noreferrer"
              onClick={(event) => event.stopPropagation()}
              className={cn(
                triggerClassName,
                "inline-flex items-center gap-1.5",
              )}
            >
              <ExternalLinkIcon className="size-3.5" />
              <span>Diagnostics</span>
            </Link>
          )}
        </TabsList>
        <TabsContent value="summary" className="m-0 space-y-3">
          {gmailSendOutput ? (
            <GmailSendOutcome
              output={gmailSendOutput}
              failureReason={block.failure_reason}
            />
          ) : (
            <BlockDetailFailure
              block={block}
              onViewScreenshot={onViewScreenshot}
              onFix={onFix}
              statedFailureHeadline={statedFailureHeadline}
            />
          )}
          <FieldList
            fields={summaryFields}
            emptyText="No additional summary data."
          />
        </TabsContent>
        <TabsContent value="inputs" className="m-0">
          <FieldList fields={inputFields} emptyText="No block inputs found." />
        </TabsContent>
        <TabsContent value="outputs" className="m-0">
          {hasOutput ? (
            <JsonExplorer value={outputValue} rootLabel={outputRootLabel} />
          ) : (
            <div className="text-xs text-muted-foreground dark:text-slate-500">
              No block output.
            </div>
          )}
        </TabsContent>
      </Tabs>
    </div>
  );
}

export { BlockInspector, JsonExplorer };
