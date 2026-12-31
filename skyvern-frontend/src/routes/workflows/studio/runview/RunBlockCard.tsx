import {
  ChatBubbleIcon,
  CodeIcon,
  ExternalLinkIcon,
  FileIcon,
  FileTextIcon,
  GearIcon,
  GlobeIcon,
  Link2Icon,
  LockClosedIcon,
  TableIcon,
  TextAlignLeftIcon,
} from "@radix-ui/react-icons";
import {
  createContext,
  Fragment,
  useContext,
  useEffect,
  useId,
  useLayoutEffect,
  useRef,
  useState,
  type HTMLAttributes,
  type ReactNode,
} from "react";
import { Link } from "react-router-dom";

import { Status } from "@/api/types";
import { Button } from "@/components/ui/button";
import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import { statusIsAFailureType } from "@/routes/tasks/types";
import { splitJinjaReferences } from "@/routes/workflows/editor/doc/docTextUtils";
import { workflowBlockTitle } from "@/routes/workflows/editor/nodes/types";
import { WorkflowBlockIcon } from "@/routes/workflows/editor/nodes/WorkflowBlockIcon";
import { cn } from "@/util/utils";
import type {
  WorkflowBlock,
  WorkflowParameter,
} from "../../types/workflowTypes";
import type {
  WorkflowRunBlock,
  WorkflowRunTimelineItem,
} from "../../types/workflowRunTypes";
import { StatusDot } from "../../workflowRun/StatusDot";
import type { WorkflowRunOverviewActiveElement } from "../../workflowRun/WorkflowRunOverview";
import { getLimitNote } from "../../workflowRun/workflowTimelineUtils";
import { visitWorkflowBlocks } from "../../workflowBlockUtils";
import { PANE_HEADER_ICON_BUTTON_CLASS } from "../constants";
import { ControlTooltip } from "../ControlTooltip";
import { getDiagnosticsPath } from "./blockDiagnosticsPath";
import type { BlockView } from "./blockResult";
import { ResultLink, ResultParts } from "./BlockResultViews";
import { OverviewCodeBlock } from "./OverviewCodeBlock";
import { resolveCardSelection } from "./cardSelection";
import { ShowValues } from "./ShowValues";
import { openedTitle, pageAddress, STOP_TITLE, waitTitle } from "./stepAnswers";
import {
  definitionCardPrompt,
  type BlockCardPrompt,
  type BlockCardRow,
} from "./blockCardPrompt";
import { collectBlockPrompts, type BlockPromptField } from "./blockPrompts";
import { nameOf } from "./useBlockView";
import {
  CONFIGURED_CREDENTIALS_HEADING,
  CONFIGURED_CREDENTIALS_NOTE,
  CREDENTIAL_HEADING,
  referenceRoot,
  resolvePillTarget,
  resolveVariableRunValue,
  RunValueSourcesContext,
  VALUE_HEADING,
  type PillResolution,
  type RunParameterEntry,
} from "./variableRunValue";

// The negative margins keep the 44px hover zone out of the header's layout, so the row and title size as before.
const CORNER_ZONE_CLASS =
  "group/corner -mb-2 -ml-2 -mr-3 -mt-3 flex shrink-0 p-2";
// Shown only on corner hover or keyboard focus; always shown where there is no hover (touch).
const CORNER_LINK_CLASS =
  "opacity-0 transition-opacity focus-visible:opacity-100 group-hover/corner:opacity-100 [@media(hover:none)]:opacity-100";

// One step above the card's elevation 3, so the filled chip shape reads on it.
const CARD_CHIP_CLASS =
  "inline-flex items-center gap-[5px] whitespace-nowrap rounded-md border border-transparent py-0.5 pl-[7px] pr-[9px] text-[13px] text-muted-foreground outline-none hover:bg-slate-elevation5 hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring bg-slate-elevation4 aria-pressed:border-border aria-pressed:bg-slate-elevation5 aria-pressed:text-foreground max-md:min-h-10 max-md:px-2.5";

// Fixed px sizing so the pill is identical in the URL line and in the prompt text.
const VARIABLE_PILL_CLASS =
  "rounded-sm bg-slate-elevation4 px-1.5 py-0.5 align-baseline text-[13px] font-normal leading-[18px] text-foreground/90 outline-none focus-visible:ring-1 focus-visible:ring-ring";

// True while the enclosing ClampedText hides overflow, so pills there leave the tab order.
const ClampedContext = createContext(false);

// Overflow is measured on the element and on any descendant marked data-clamp, which clamps itself.
function useClamp<T extends HTMLElement>(resetKey: string, summarized = false) {
  const ref = useRef<T | null>(null);
  const [expanded, setExpanded] = useState(false);
  const [overflows, setOverflows] = useState(false);

  useLayoutEffect(() => {
    setExpanded(false);
  }, [resetKey]);

  useLayoutEffect(() => {
    const el = ref.current;
    if (!el || expanded) return;
    const targets = [el, ...el.querySelectorAll<HTMLElement>("[data-clamp]")];
    const measure = () =>
      setOverflows(
        targets.some((target) => target.scrollHeight > target.clientHeight),
      );
    measure();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(measure);
    targets.forEach((target) => observer.observe(target));
    return () => observer.disconnect();
  }, [resetKey, expanded]);

  const toggle =
    overflows || summarized || expanded ? (
      <button
        type="button"
        aria-expanded={expanded}
        onClick={() => setExpanded((open) => !open)}
        className="mt-1 rounded text-xs text-muted-foreground hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring max-md:min-h-10 max-md:text-[13px]"
      >
        {expanded ? "Show less" : "Show more"}
      </button>
    ) : null;
  return { ref, expanded, clamped: overflows && !expanded, toggle };
}

function ClampedText({
  resetKey,
  pills = false,
  lines = 3,
  className,
  textClassName = "whitespace-pre-wrap break-words text-sm text-tertiary-foreground",
  children,
}: {
  resetKey: string;
  pills?: boolean;
  lines?: 2 | 3;
  className?: string;
  textClassName?: string;
  children: ReactNode | ((expanded: boolean) => ReactNode);
}) {
  const { ref, expanded, clamped, toggle } =
    useClamp<HTMLParagraphElement>(resetKey);

  return (
    <div className={className}>
      <p
        ref={ref}
        className={cn(
          cn(textClassName, pills && "leading-[1.7]"),
          expanded && "max-h-40 overflow-y-auto",
          !expanded && (lines === 2 ? "line-clamp-2" : "line-clamp-3"),
        )}
      >
        <ClampedContext.Provider value={clamped}>
          {typeof children === "function" ? children(expanded) : children}
        </ClampedContext.Provider>
      </p>
      {toggle}
    </div>
  );
}

function ClampedRows({
  rows,
  runParameters,
  className,
}: {
  rows: Array<BlockCardRow>;
  runParameters: Array<RunParameterEntry>;
  className?: string;
}) {
  const { ref, expanded, clamped, toggle } = useClamp<HTMLDListElement>(
    rows.map((row) => `${row.label}\n${row.value}`).join("\n"),
    rows.some((row) => row.summary !== undefined),
  );

  return (
    <div className={className}>
      <dl
        ref={ref}
        className={cn(
          "grid grid-cols-[auto_minmax(0,1fr)] gap-x-3 gap-y-0.5 text-sm leading-[1.7]",
          expanded && "max-h-40 overflow-y-auto",
        )}
      >
        <ClampedContext.Provider value={clamped}>
          {rows
            .filter((row) => expanded || !row.expandedOnly)
            .map((row) => (
              <Fragment key={row.label}>
                <dt className="text-muted-foreground">{row.label}</dt>
                <dd
                  data-clamp
                  className={cn(
                    "min-w-0 whitespace-pre-line text-tertiary-foreground [overflow-wrap:anywhere]",
                    !expanded &&
                      (row.oneLine ? "line-clamp-1" : "line-clamp-2"),
                  )}
                >
                  <TemplateText
                    value={expanded ? row.value : (row.summary ?? row.value)}
                    runParameters={runParameters}
                  />
                </dd>
              </Fragment>
            ))}
        </ClampedContext.Provider>
      </dl>
      {toggle}
    </div>
  );
}

function VariableTypeGlyph({ parameter }: { parameter?: WorkflowParameter }) {
  const glyph = "shrink-0 text-muted-foreground";
  const type = parameter?.workflow_parameter_type;
  switch (type) {
    case undefined:
      return (
        <Link2Icon aria-hidden className={cn(glyph, "size-3 self-center")} />
      );
    case "file_url":
      return (
        <FileIcon aria-hidden className={cn(glyph, "size-3 self-center")} />
      );
    case "credential_id":
      return (
        <LockClosedIcon
          aria-hidden
          className={cn(glyph, "size-3 self-center")}
        />
      );
    default: {
      const letter = {
        string: "T",
        integer: "#",
        float: "#",
        boolean: "?",
        json: "{}",
      }[type];
      return (
        <span
          aria-hidden
          className={cn(glyph, "font-mono text-[10px] font-semibold")}
        >
          {letter}
        </span>
      );
    }
  }
}

function PillResolutionView({ resolution }: { resolution: PillResolution }) {
  switch (resolution.kind) {
    case "value":
      return (
        <>
          <div className="text-xs text-muted-foreground">{VALUE_HEADING}</div>
          <div
            className={cn(
              "max-h-60 overflow-y-auto whitespace-pre-wrap text-xs [overflow-wrap:anywhere]",
              resolution.mono && "font-mono",
            )}
          >
            {resolution.text}
          </div>
          {resolution.note ? (
            <div className="mt-1 text-xs text-muted-foreground">
              {resolution.note}
            </div>
          ) : null}
        </>
      );
    case "credential": {
      const several = resolution.ids.length > 1;
      return (
        <>
          <div className="text-xs text-muted-foreground">
            {several ? CONFIGURED_CREDENTIALS_HEADING : CREDENTIAL_HEADING}
          </div>
          <div className="break-all font-mono text-xs">
            {resolution.ids.map((id) => (
              <div key={id}>{id}</div>
            ))}
          </div>
          {several ? (
            <div className="mt-1 text-xs text-muted-foreground">
              {CONFIGURED_CREDENTIALS_NOTE}
            </div>
          ) : null}
        </>
      );
    }
    case "hidden":
      return (
        <>
          <div className="text-xs">Hidden</div>
          <div className="text-xs text-muted-foreground">{resolution.note}</div>
        </>
      );
    case "none":
      return null;
    case "missing":
      return (
        <div className="text-xs text-muted-foreground">{resolution.text}</div>
      );
    case "expression":
      return (
        <>
          <div className="text-xs text-muted-foreground">
            Run input {resolution.input.key}
          </div>
          <PillResolutionView resolution={resolution.input.resolution} />
        </>
      );
  }
}

// Characters kept on the glyph's line, so the glyph never sits alone when the pill wraps.
const WIDE_PILL_HEAD = 6;

function VariablePill({
  reference,
  runParameters,
  wide,
  inFlow,
}: {
  reference: string;
  runParameters: Array<RunParameterEntry>;
  wide: boolean;
  inFlow: boolean;
}) {
  const clamped = useContext(ClampedContext);
  const sources = useContext(RunValueSourcesContext);
  const key = referenceRoot(reference);
  const entry = runParameters.find(([name]) => name === key);
  const scope = {
    workflowRunId: sources?.workflowRunId ?? null,
    workflowId: sources?.workflowId ?? null,
    workflowPermanentId: sources?.workflowPermanentId ?? null,
    workflowTitle: sources?.workflowTitle ?? null,
    browserSessionId: sources?.browserSessionId ?? null,
    definitionParameters: sources?.definitionParameters ?? [],
    definitionBlocks: sources?.definitionBlocks ?? [],
    timeline: sources?.timeline ?? [],
    outputSections: sources?.outputSections,
    runOutputs: sources?.runOutputs,
    hidesValuesOf: sources?.hidesValuesOf,
    inputs: runParameters,
    selectedBlock: sources
      ? (resolveCardSelection(sources.activeItem, sources.timeline)?.block ??
        null)
      : null,
  };
  const resolution = resolveVariableRunValue(reference, scope);
  const hasTooltip = resolution.kind !== "none";
  const showValue = sources?.showValue;
  const target =
    showValue && hasTooltip ? resolvePillTarget(reference, scope) : null;
  // A span, not a <button>: a wide pill wraps across lines, which an inline-block button cannot.
  const clickable: HTMLAttributes<HTMLSpanElement> =
    target && showValue
      ? {
          role: "button",
          "aria-label": `Show ${reference.trim()} in ${target.view === "inputs" ? "Inputs" : "Outputs"}`,
          onClick: () => showValue(target),
          onKeyDown: (event) => {
            if (event.key !== "Enter" && event.key !== " ") return;
            event.preventDefault();
            showValue(target);
          },
        }
      : {};
  const chip = (
    <span
      tabIndex={hasTooltip ? (clamped ? -1 : 0) : undefined}
      {...clickable}
      className={cn(
        VARIABLE_PILL_CLASS,
        clickable.role && "cursor-pointer",
        wide
          ? "box-decoration-clone [overflow-wrap:anywhere] focus-visible:ring-inset"
          : "inline-flex max-w-[min(14rem,100%)] items-baseline gap-1.5",
      )}
    >
      {wide ? (
        <>
          <span className="whitespace-nowrap [&>:first-child]:mr-1.5 [&>svg]:inline">
            <VariableTypeGlyph parameter={entry?.[2]} />
            {reference.slice(0, WIDE_PILL_HEAD)}
          </span>
          {reference
            .slice(WIDE_PILL_HEAD)
            .split(/(?<=[._])/)
            .map((piece, index) => (
              <Fragment key={index}>
                {index > 0 ? <wbr /> : null}
                {piece}
              </Fragment>
            ))}
        </>
      ) : (
        <>
          <VariableTypeGlyph parameter={entry?.[2]} />
          <span className="min-w-0 truncate">{reference}</span>
        </>
      )}
    </span>
  );
  const pill = !hasTooltip ? (
    chip
  ) : (
    <Tooltip>
      <TooltipTrigger asChild>{chip}</TooltipTrigger>
      <TooltipContent side="top" className="max-w-xs">
        <PillResolutionView resolution={resolution} />
      </TooltipContent>
    </Tooltip>
  );
  // Line breaking ignores the padding each wrapped fragment clones, so the wrapper reserves it.
  return wide && !inFlow ? <span className="block pr-1.5">{pill}</span> : pill;
}

function isSoleReference(value: string): boolean {
  const parts = splitJinjaReferences(value);
  return (
    parts.filter((part) => typeof part !== "string").length === 1 &&
    parts.every((part) => typeof part !== "string" || !part.trim())
  );
}

function TemplateText({
  value,
  runParameters,
  inFlow = false,
}: {
  value: string;
  runParameters: Array<RunParameterEntry>;
  inFlow?: boolean;
}) {
  const parts = splitJinjaReferences(value);
  const sole = isSoleReference(value);
  return (
    <>
      {parts.map((part, i) =>
        typeof part === "string" ? (
          sole ? null : (
            <Fragment key={i}>{part}</Fragment>
          )
        ) : (
          <VariablePill
            key={i}
            reference={part.ref}
            runParameters={runParameters}
            wide={sole}
            inFlow={inFlow}
          />
        ),
      )}
    </>
  );
}

function findDefinitionBlock(
  blocks: Array<WorkflowBlock>,
  label: string | null,
): WorkflowBlock | null {
  if (!label) return null;
  let found: WorkflowBlock | null = null;
  visitWorkflowBlocks(blocks, (candidate) => {
    if (candidate.label !== label) return;
    found = candidate;
    return false;
  });
  return found;
}

function stringField(source: object, key: string): string | null {
  const value = (source as Record<string, unknown>)[key];
  return typeof value === "string" && value.trim() ? value : null;
}

function resolvePrompt(
  block: WorkflowRunBlock,
  definitionBlocks: Array<WorkflowBlock>,
): BlockCardPrompt {
  const definition = findDefinitionBlock(definitionBlocks, block.label);
  if (definition) {
    const typed = definitionCardPrompt(definition);
    if (typed) return typed;
    const fields =
      collectBlockPrompts([definition]).find(
        (prompt) => prompt.blockLabel === definition.label,
      )?.fields ?? [];
    const body = stringField(definition, "body");
    if (body) fields.push({ fieldLabel: "Body", prompt: body });
    return { fields, url: stringField(definition, "url") };
  }
  const fields: Array<BlockPromptField> = [];
  for (const [fieldLabel, key] of [
    ["Navigation goal", "navigation_goal"],
    ["Extraction goal", "data_extraction_goal"],
    ["Prompt", "prompt"],
    ["Body", "body"],
  ] as const) {
    const prompt = stringField(block, key);
    if (prompt) fields.push({ fieldLabel, prompt });
  }
  return { fields, url: stringField(block, "url") };
}

function triggeredRunId(block: WorkflowRunBlock): string | null {
  const output = block.output;
  if (
    block.block_type !== "workflow_trigger" ||
    output === null ||
    typeof output !== "object" ||
    Array.isArray(output)
  ) {
    return null;
  }
  return stringField(output, "workflow_run_id");
}

function resolveCode(
  block: WorkflowRunBlock,
  definitionBlocks: Array<WorkflowBlock>,
): string | null {
  if (block.block_type !== "code") return null;
  const definition = findDefinitionBlock(definitionBlocks, block.label);
  return definition ? stringField(definition, "code") : null;
}

function resolveRequestBody(
  block: WorkflowRunBlock,
  definitionBlocks: Array<WorkflowBlock>,
): string | null {
  if (block.block_type !== "http_request") return null;
  const definition = findDefinitionBlock(definitionBlocks, block.label);
  const body: unknown =
    definition?.block_type === "http_request" ? definition.body : null;
  if (typeof body === "string") {
    if (!body.trim()) return null;
    try {
      return JSON.stringify(JSON.parse(body), null, 2);
    } catch {
      return body;
    }
  }
  if (body === null || typeof body !== "object") return null;
  if (Object.keys(body).length === 0) return null;
  return JSON.stringify(body, null, 2);
}

type CardPanel = "summary" | "prompt" | "body" | "code" | "outputs";

function RunBlockCard({
  activeItem,
  timeline,
  runFinalized,
  definitionBlocks = [],
  runParameters = [],
  view = null,
  inPane = null,
  errorShown = false,
  onShowPages,
  closedBlockId = null,
  onClosedBlockIdChange,
}: {
  activeItem: WorkflowRunOverviewActiveElement;
  timeline: Array<WorkflowRunTimelineItem>;
  runFinalized: boolean;
  definitionBlocks?: Array<WorkflowBlock>;
  runParameters?: Array<RunParameterEntry>;
  view?: BlockView | null;
  // What of the view the big pane shows already, so that the card does not repeat it.
  inPane?: "result" | "pages" | null;
  // The error of a failed block stands on the screen already.
  errorShown?: boolean;
  // Brings the pages of the file into the big pane, while they are not there.
  onShowPages?: () => void;
  // Held by the caller so a closed card outlives its unmounting while
  // the pane shows another tab; the caller clears it when another block is
  // selected.
  closedBlockId?: string | null;
  onClosedBlockIdChange?: (blockId: string | null) => void;
}) {
  const selection = resolveCardSelection(activeItem, timeline);
  const blockId = selection?.block.workflow_run_block_id ?? null;
  const verdict =
    selection?.block.block_type === "validation" ? view?.tag : null;
  let shortVerdict = inPane === "result" ? verdict : null;
  if (inPane === "result" && selection && view) {
    const { block } = selection;
    if (
      view.failed &&
      !verdict &&
      ["agent_step", "validation", "human_interaction"].includes(
        block.block_type,
      )
    ) {
      shortVerdict = block.status === "timed_out" ? "Timed out" : "Failed";
    }
    if (
      block.block_type === "human_interaction" &&
      block.status === "canceled"
    ) {
      shortVerdict = "Canceled";
    }
    if (block.block_type === "terminate") shortVerdict = STOP_TITLE;
    if (block.block_type === "goto_url" || block.block_type === "wait") {
      const definition = findDefinitionBlock(definitionBlocks, block.label);
      shortVerdict =
        block.block_type === "wait"
          ? view.failed
            ? "Wait failed"
            : waitTitle(block, definition)
          : view.failed
            ? "Page did not open"
            : openedTitle(pageAddress(block, definition));
    }
  }
  const defaultPanel: CardPanel =
    view && (shortVerdict || verdict || !(view.failed && errorShown))
      ? "outputs"
      : "summary";
  const initialPanel = (id: string | null) =>
    id !== null && id === closedBlockId ? null : "default";
  const [openPanel, setOpenPanel] = useState<CardPanel | "default" | null>(() =>
    initialPanel(blockId),
  );
  const panelId = useId();
  const [viewerActionsSlot, setViewerActionsSlot] =
    useState<HTMLDivElement | null>(null);
  const [panelBlockId, setPanelBlockId] = useState(blockId);
  if (panelBlockId !== blockId) {
    setPanelBlockId(blockId);
    setOpenPanel(initialPanel(blockId));
  }
  // Only opening the default panel again undoes a close; picking another chip does not.
  useEffect(() => {
    if (panelBlockId === null) return;
    if (openPanel === null) {
      onClosedBlockIdChange?.(panelBlockId);
    } else if (openPanel === "default") {
      onClosedBlockIdChange?.(null);
    }
  }, [panelBlockId, openPanel, onClosedBlockIdChange]);
  if (!selection) return null;
  const { block, action } = selection;
  // These did their job, too: a Terminate block that ended the run, a check that said no, and a question to a
  // person, whose "Reject" cancels the run.
  const didItsJob =
    block.status === Status.Terminated
      ? block.block_type === "terminate" || block.block_type === "validation"
      : block.status === Status.Canceled &&
        block.block_type === "human_interaction";
  const summary =
    !didItsJob &&
    (block.status === Status.Canceled ||
      (block.status !== null && statusIsAFailureType({ status: block.status })))
      ? block.description?.replace(
          /^(?:Will|Planning to|Going to)\s+/,
          "Tried to ",
        )
      : block.description;
  const limitNote = getLimitNote(block);
  const blockTypeTitle = workflowBlockTitle[block.block_type];
  const name = nameOf(block, timeline);
  const diagnosticsTaskId = action?.task_id ?? block.task_id;
  const childRunId = triggeredRunId(block);
  const prompt = resolvePrompt(block, definitionBlocks);
  const hasPrompt =
    prompt.fields.length > 0 ||
    prompt.url !== null ||
    (prompt.settings?.length ?? 0) > 0 ||
    (prompt.headerRows?.length ?? 0) > 0;
  const requestBody = resolveRequestBody(block, definitionBlocks);
  const code = resolveCode(block, definitionBlocks);
  const panels: Array<{ id: CardPanel; label: string; icon: ReactNode }> = [];
  if (summary) {
    panels.push({
      id: "summary",
      label: "Summary",
      icon: <TextAlignLeftIcon className="size-3.5" />,
    });
  }
  if (hasPrompt) {
    panels.push(
      prompt.settingsOnly
        ? {
            id: "prompt",
            label: "Settings",
            icon: <GearIcon className="size-3.5" />,
          }
        : {
            id: "prompt",
            label: "Prompt",
            icon: <ChatBubbleIcon className="size-3.5" />,
          },
    );
  }
  if (requestBody) {
    panels.push({
      id: "body",
      label: "Body",
      icon: <FileTextIcon className="size-3.5" />,
    });
  }
  if (code) {
    panels.push({
      id: "code",
      label: "Code",
      icon: <CodeIcon className="size-3.5" />,
    });
  }
  if (view) {
    panels.push({
      id: "outputs",
      label: "Outputs",
      icon: <TableIcon className="size-3.5" />,
    });
  }
  // Until the default panel arrives, closing a chip falls back to it, so it
  // opens when it lands instead of reading as closed by the user.
  const closedPanel = panels.some((panel) => panel.id === defaultPanel)
    ? null
    : "default";
  const wantedPanel = openPanel === "default" ? defaultPanel : openPanel;
  const shownPanel = panels.some((panel) => panel.id === wantedPanel)
    ? wantedPanel
    : null;

  return (
    <TooltipProvider delayDuration={300}>
      <section
        aria-label="Selected block"
        className="shrink-0 rounded-lg bg-slate-elevation3 p-3"
      >
        <div className="flex items-start gap-2">
          <div className="min-w-0 flex-1">
            <div className="flex min-w-0 items-center gap-2">
              <StatusDot status={block.status} isFinalized={runFinalized} />
              <WorkflowBlockIcon
                workflowBlockType={block.block_type}
                className="size-4 shrink-0 text-tertiary-foreground"
              />
              <span
                title={name}
                className="min-w-0 truncate text-sm font-semibold text-foreground"
              >
                {name}
              </span>
            </div>
            {name === blockTypeTitle ? null : (
              <div className="mt-0.5 text-xs text-muted-foreground">
                {blockTypeTitle}
              </div>
            )}
          </div>
          {childRunId ? (
            <div className={CORNER_ZONE_CLASS}>
              <ControlTooltip content="Triggered run">
                <Link
                  to={`/runs/${childRunId}`}
                  aria-label="Triggered run"
                  target="_blank"
                  rel="noreferrer"
                  onClick={(event) => event.stopPropagation()}
                  className={cn(
                    PANE_HEADER_ICON_BUTTON_CLASS,
                    CORNER_LINK_CLASS,
                  )}
                >
                  <ExternalLinkIcon className="h-3.5 w-3.5" />
                </Link>
              </ControlTooltip>
            </div>
          ) : diagnosticsTaskId ? (
            <div className={CORNER_ZONE_CLASS}>
              <ControlTooltip content="Diagnostics">
                <Link
                  to={getDiagnosticsPath(diagnosticsTaskId, block, action)}
                  aria-label="Diagnostics"
                  target="_blank"
                  rel="noreferrer"
                  onClick={(event) => event.stopPropagation()}
                  className={cn(
                    PANE_HEADER_ICON_BUTTON_CLASS,
                    CORNER_LINK_CLASS,
                  )}
                >
                  <ExternalLinkIcon className="h-3.5 w-3.5" />
                </Link>
              </ControlTooltip>
            </div>
          ) : null}
        </div>
        {limitNote && (
          <div className="mt-2 text-xs text-warning-text">{limitNote}</div>
        )}
        {panels.length > 0 ? (
          <div className="mt-2.5 flex flex-wrap items-center gap-1.5">
            {panels.map((panel) => (
              <button
                key={panel.id}
                type="button"
                aria-pressed={shownPanel === panel.id}
                aria-controls={shownPanel === panel.id ? panelId : undefined}
                onClick={() =>
                  setOpenPanel(
                    shownPanel === panel.id
                      ? closedPanel
                      : panel.id === defaultPanel
                        ? "default"
                        : panel.id,
                  )
                }
                className={CARD_CHIP_CLASS}
              >
                {panel.icon}
                {panel.label}
              </button>
            ))}
            <div ref={setViewerActionsSlot} className="ml-auto" />
          </div>
        ) : null}
        {shownPanel === "summary" && summary ? (
          <div id={panelId} className="mt-2.5">
            <ClampedText resetKey={summary}>{summary}</ClampedText>
          </div>
        ) : null}
        {shownPanel === "outputs" && view ? (
          <div id={panelId} className="mt-2.5 space-y-2">
            <ClampedText
              resetKey={shortVerdict ?? view.sentence}
              textClassName="break-words text-sm font-medium text-foreground"
            >
              {shortVerdict ?? view.sentence}
            </ClampedText>
            {!shortVerdict && view.detail ? (
              <ClampedText resetKey={view.detail}>{view.detail}</ClampedText>
            ) : null}
            {inPane !== "result" && view.dotted && view.pages.length === 0 ? (
              <div
                // A file's row brings this room along, and a name doesn't.
                className={cn(view.made[0]?.label && "pb-3 max-md:pb-[18px]")}
              >
                <ShowValues blockId={block.workflow_run_block_id} />
              </div>
            ) : null}
            {inPane !== "result" && view.made.length > 0 ? (
              // On a phone the whole pane scrolls, and not a box inside it.
              <div className="overflow-auto md:max-h-[30vh]">
                <ResultParts
                  small
                  parts={view.made}
                  dotted={view.dotted}
                  blockId={block.workflow_run_block_id}
                />
              </div>
            ) : null}
            {onShowPages ? (
              <Button
                size="sm"
                variant="secondary"
                onClick={onShowPages}
                className="h-7 gap-1.5 px-2 max-md:h-10 max-md:px-3"
              >
                <FileTextIcon className="size-3.5" />
                Show the page
              </Button>
            ) : null}
            {inPane === null && view.link ? (
              <ResultLink link={view.link} />
            ) : null}
          </div>
        ) : null}
        {shownPanel === "body" && requestBody ? (
          <div id={panelId} className="mt-2.5">
            <OverviewCodeBlock
              value={requestBody}
              actionsContainer={viewerActionsSlot}
            />
          </div>
        ) : null}
        {shownPanel === "code" && code ? (
          <div id={panelId} className="mt-2.5">
            <OverviewCodeBlock
              value={code}
              language="python"
              actionsContainer={viewerActionsSlot}
            />
          </div>
        ) : null}
        {shownPanel === "prompt" ? (
          <div id={panelId} className="mt-2.5 space-y-1.5">
            {prompt.headerRows && prompt.headerRows.length > 0 ? (
              <ClampedRows
                rows={prompt.headerRows}
                runParameters={runParameters}
                className={cn(
                  prompt.fields.length > 0 && "border-b border-border pb-2",
                )}
              />
            ) : null}
            {prompt.settings?.map((setting, index) => (
              <ClampedText
                key={index}
                resetKey={setting}
                textClassName="min-w-0 text-sm leading-[1.7] text-muted-foreground [overflow-wrap:anywhere]"
              >
                <TemplateText value={setting} runParameters={runParameters} />
              </ClampedText>
            ))}
            {prompt.url ? (
              <div className="flex min-w-0 items-start gap-1.5 text-sm leading-[1.7] text-muted-foreground">
                <GlobeIcon className="mt-[0.3rem] size-3.5 shrink-0" />
                <ClampedText
                  resetKey={prompt.url}
                  className="min-w-0 flex-1"
                  textClassName="[overflow-wrap:anywhere]"
                >
                  <TemplateText
                    value={prompt.url}
                    runParameters={runParameters}
                  />
                </ClampedText>
              </div>
            ) : null}
            {prompt.fields.length > 0 ? (
              <ClampedText
                pills
                lines={prompt.briefFields ? 2 : 3}
                resetKey={prompt.fields.map((field) => field.prompt).join("\n")}
              >
                {(expanded) =>
                  prompt.fields.map((field, index) => {
                    const beside =
                      prompt.inlineLabels === true &&
                      isSoleReference(field.prompt);
                    return (
                      <span
                        key={index}
                        className={cn(
                          "block",
                          beside && "pr-1.5",
                          index > 0 && "mt-1.5",
                        )}
                      >
                        {prompt.inlineLabels || prompt.fields.length > 1 ? (
                          <span
                            className={cn(
                              "text-xs font-medium text-muted-foreground",
                              prompt.inlineLabels ? "mr-2" : "block",
                            )}
                          >
                            {field.fieldLabel}
                          </span>
                        ) : null}
                        <TemplateText
                          value={
                            prompt.briefFields && !expanded
                              ? field.prompt.replace(/\n\s*\n/g, "\n")
                              : field.prompt
                          }
                          runParameters={runParameters}
                          inFlow={beside}
                        />
                      </span>
                    );
                  })
                }
              </ClampedText>
            ) : null}
          </div>
        ) : null}
      </section>
    </TooltipProvider>
  );
}

export { RunBlockCard };
