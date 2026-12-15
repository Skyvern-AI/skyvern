import {
  ChatBubbleIcon,
  ExternalLinkIcon,
  FileIcon,
  GlobeIcon,
  Link2Icon,
  LockClosedIcon,
  TextAlignLeftIcon,
} from "@radix-ui/react-icons";
import {
  createContext,
  Fragment,
  useContext,
  useId,
  useLayoutEffect,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { Link } from "react-router-dom";

import type { ActionsApiResponse } from "@/api/types";
import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import { splitJinjaReferences } from "@/routes/workflows/editor/doc/docTextUtils";
import { workflowBlockTitle } from "@/routes/workflows/editor/nodes/types";
import { WorkflowBlockIcon } from "@/routes/workflows/editor/nodes/WorkflowBlockIcon";
import { cn } from "@/util/utils";
import type {
  WorkflowBlock,
  WorkflowParameter,
} from "../../types/workflowTypes";
import {
  isAction,
  isObserverThought,
  isWorkflowRunBlock,
  readSendEmailOutput,
  sendEmailOutcomeSummary,
  type SendEmailOutput,
  type WorkflowRunBlock,
  type WorkflowRunTimelineItem,
} from "../../types/workflowRunTypes";
import { StatusDot } from "../../workflowRun/StatusDot";
import type { WorkflowRunOverviewActiveElement } from "../../workflowRun/WorkflowRunOverview";
import { visitWorkflowBlocks } from "../../workflowBlockUtils";
import {
  findBlockSurroundingAction,
  findBlockSurroundingThought,
} from "../../workflowRun/workflowTimelineUtils";
import { PANE_HEADER_ICON_BUTTON_CLASS } from "../constants";
import { ControlTooltip } from "../ControlTooltip";
import { getDiagnosticsPath } from "./blockDiagnosticsPath";
import { definitionCardPrompt, type BlockCardPrompt } from "./blockCardPrompt";
import { collectBlockPrompts, type BlockPromptField } from "./blockPrompts";

type CardSelection = {
  block: WorkflowRunBlock;
  action: ActionsApiResponse | null;
};

// The negative margins keep the 44px hover zone out of the header's layout, so the row and title size as before.
const CORNER_ZONE_CLASS =
  "group/corner -mb-2 -ml-2 -mr-3 -mt-3 flex shrink-0 p-2";
// Shown only on corner hover or keyboard focus; always shown where there is no hover (touch).
const CORNER_LINK_CLASS =
  "opacity-0 transition-opacity focus-visible:opacity-100 group-hover/corner:opacity-100 [@media(hover:none)]:opacity-100";

function resolveCardSelection(
  activeItem: WorkflowRunOverviewActiveElement,
  timeline: Array<WorkflowRunTimelineItem>,
): CardSelection | null {
  if (activeItem === null || activeItem === "stream") return null;
  if (isAction(activeItem)) {
    const block = findBlockSurroundingAction(timeline, activeItem.action_id);
    return block ? { block, action: activeItem } : null;
  }
  if (isObserverThought(activeItem)) {
    const block = findBlockSurroundingThought(timeline, activeItem.thought_id);
    return block ? { block, action: null } : null;
  }
  if (isWorkflowRunBlock(activeItem)) {
    return { block: activeItem, action: null };
  }
  return null;
}

type RunParameterEntry = [string, unknown, WorkflowParameter?];

// One step above the card's elevation 3, so the filled chip shape reads on it.
const CARD_CHIP_CLASS =
  "inline-flex items-center gap-[5px] whitespace-nowrap rounded-md border border-transparent py-0.5 pl-[7px] pr-[9px] text-[13px] text-muted-foreground outline-none hover:bg-slate-elevation5 hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring bg-slate-elevation4 aria-pressed:border-border aria-pressed:bg-slate-elevation5 aria-pressed:text-foreground";

// Fixed px sizing so the pill is identical in the URL line and in the prompt text.
const VARIABLE_PILL_CLASS =
  "rounded-sm bg-slate-elevation4 px-1.5 py-0.5 align-baseline text-[13px] font-normal leading-[18px] text-foreground/90 outline-none focus-visible:ring-1 focus-visible:ring-ring";

// True while the enclosing ClampedText hides overflow, so pills there leave the tab order.
const ClampedContext = createContext(false);

function ClampedText({
  resetKey,
  pills = false,
  children,
}: {
  resetKey: string;
  pills?: boolean;
  children: ReactNode;
}) {
  const ref = useRef<HTMLParagraphElement | null>(null);
  const [expanded, setExpanded] = useState(false);
  const [overflows, setOverflows] = useState(false);

  useLayoutEffect(() => {
    setExpanded(false);
  }, [resetKey]);

  useLayoutEffect(() => {
    const el = ref.current;
    if (!el || expanded) return;
    const measure = () => setOverflows(el.scrollHeight > el.clientHeight);
    measure();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(measure);
    observer.observe(el);
    return () => observer.disconnect();
  }, [resetKey, expanded]);

  return (
    <div>
      <p
        ref={ref}
        className={cn(
          cn(
            "whitespace-pre-wrap break-words text-sm text-tertiary-foreground",
            pills && "leading-[1.7]",
          ),
          expanded ? "max-h-40 overflow-y-auto" : "line-clamp-3",
        )}
      >
        <ClampedContext.Provider value={overflows && !expanded}>
          {children}
        </ClampedContext.Provider>
      </p>
      {overflows || expanded ? (
        <button
          type="button"
          aria-expanded={expanded}
          onClick={() => setExpanded((open) => !open)}
          className="mt-1 rounded text-xs text-muted-foreground hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
        >
          {expanded ? "Show less" : "Show more"}
        </button>
      ) : null}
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

function formatRunValue(entry: RunParameterEntry): string {
  const [, value, parameter] = entry;
  if (
    parameter?.sensitivity === "secret" ||
    parameter?.sensitivity === "redacted"
  ) {
    return "Hidden";
  }
  if (value === null || value === undefined || value === "") return "Empty";
  return typeof value === "string" ? value : JSON.stringify(value, null, 2);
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
  // `{{ x | default('') }}`, `{{ x.y }}`, `{{ x[0] }}` and `{{ x+1 }}` all read run input `x`.
  const key = reference.trim().match(/^[A-Za-z_]\w*/)?.[0] ?? "";
  const entry = runParameters.find(([name]) => name === key);
  const pill = (
    <Tooltip>
      <TooltipTrigger asChild>
        <span
          tabIndex={clamped ? -1 : 0}
          className={cn(
            VARIABLE_PILL_CLASS,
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
      </TooltipTrigger>
      <TooltipContent
        side="top"
        className="max-w-xs border border-border bg-slate-elevation5 text-foreground"
      >
        {entry ? (
          <>
            <div className="text-xs text-muted-foreground">
              {reference.trim() === key ? "Ran with" : `Run input ${key}`}
            </div>
            <div
              className={cn(
                "max-h-60 overflow-y-auto whitespace-pre-wrap text-xs",
                typeof entry[1] === "object" && entry[1] !== null
                  ? "font-mono"
                  : "break-words",
              )}
            >
              {formatRunValue(entry)}
            </div>
          </>
        ) : (
          <div className="text-xs text-muted-foreground">Not a run input</div>
        )}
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
  if (block.block_type === "code") return { fields: [], url: null };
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

type CardPanel = "summary" | "prompt";

function SentEmailSummary({ sent }: { sent: SendEmailOutput }) {
  const rows: Array<[string, string]> = [
    ["To", sent.to.join(", ")],
    ["Cc", sent.cc.join(", ")],
    ["Bcc", sent.bcc.join(", ")],
    ["Subject", sent.subject ?? ""],
    ["Attachments", sent.attachments.join(", ")],
  ];
  return (
    <div className="space-y-1.5 text-sm">
      <p className="font-medium text-foreground">
        {sendEmailOutcomeSummary(sent)}
      </p>
      <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1">
        {rows
          .filter(([, value]) => value)
          .map(([label, value]) => (
            <Fragment key={label}>
              <dt className="text-muted-foreground">{label}</dt>
              <dd className="min-w-0 [overflow-wrap:anywhere]">{value}</dd>
            </Fragment>
          ))}
      </dl>
    </div>
  );
}

function RunBlockCard({
  activeItem,
  timeline,
  runFinalized,
  definitionBlocks = [],
  runParameters = [],
}: {
  activeItem: WorkflowRunOverviewActiveElement;
  timeline: Array<WorkflowRunTimelineItem>;
  runFinalized: boolean;
  definitionBlocks?: Array<WorkflowBlock>;
  runParameters?: Array<RunParameterEntry>;
}) {
  const [openPanel, setOpenPanel] = useState<CardPanel | null>(null);
  const panelId = useId();
  const selection = resolveCardSelection(activeItem, timeline);
  const blockId = selection?.block.workflow_run_block_id ?? null;
  const [panelBlockId, setPanelBlockId] = useState(blockId);
  if (panelBlockId !== blockId) {
    setPanelBlockId(blockId);
    setOpenPanel(null);
  }
  if (!selection) return null;
  const { block, action } = selection;
  const blockTypeTitle = workflowBlockTitle[block.block_type];
  const diagnosticsTaskId = action?.task_id ?? block.task_id;
  const childRunId = triggeredRunId(block);
  const prompt = resolvePrompt(block, definitionBlocks);
  const hasPrompt = prompt.fields.length > 0 || prompt.url !== null;
  const sent =
    block.block_type === "send_email"
      ? readSendEmailOutput(block.output)
      : null;
  const panels: Array<{ id: CardPanel; label: string; icon: ReactNode }> = [];
  if (block.description || sent) {
    panels.push({
      id: "summary",
      label: "Summary",
      icon: <TextAlignLeftIcon className="size-3.5" />,
    });
  }
  if (hasPrompt) {
    panels.push({
      id: "prompt",
      label: "Prompt",
      icon: <ChatBubbleIcon className="size-3.5" />,
    });
  }
  const shownPanel = panels.some((panel) => panel.id === openPanel)
    ? openPanel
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
                title={block.label ?? blockTypeTitle}
                className="min-w-0 truncate text-sm font-semibold text-foreground"
              >
                {block.label ?? blockTypeTitle}
              </span>
            </div>
            {block.label ? (
              <div className="mt-0.5 text-xs text-muted-foreground">
                {blockTypeTitle}
              </div>
            ) : null}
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
        {panels.length > 0 ? (
          <div className="mt-2.5 flex flex-wrap gap-1.5">
            {panels.map((panel) => (
              <button
                key={panel.id}
                type="button"
                aria-pressed={shownPanel === panel.id}
                aria-controls={shownPanel === panel.id ? panelId : undefined}
                onClick={() =>
                  setOpenPanel((open) => (open === panel.id ? null : panel.id))
                }
                className={CARD_CHIP_CLASS}
              >
                {panel.icon}
                {panel.label}
              </button>
            ))}
          </div>
        ) : null}
        {shownPanel === "summary" ? (
          <div id={panelId} className="mt-2.5 space-y-2">
            {sent ? <SentEmailSummary sent={sent} /> : null}
            {block.description ? (
              <ClampedText resetKey={block.description}>
                {block.description}
              </ClampedText>
            ) : null}
          </div>
        ) : null}
        {shownPanel === "prompt" ? (
          <div id={panelId} className="mt-2.5 space-y-1.5">
            {prompt.url ? (
              <div className="flex min-w-0 items-start gap-1.5 text-sm leading-[1.7] text-muted-foreground">
                <GlobeIcon className="mt-[0.3rem] size-3.5 shrink-0" />
                <span className="line-clamp-2 min-w-0 [overflow-wrap:anywhere]">
                  <TemplateText
                    value={prompt.url}
                    runParameters={runParameters}
                  />
                </span>
              </div>
            ) : null}
            {prompt.fields.length > 0 ? (
              <ClampedText
                pills
                resetKey={prompt.fields.map((field) => field.prompt).join("\n")}
              >
                {prompt.fields.map((field, index) => {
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
                        value={field.prompt}
                        runParameters={runParameters}
                        inFlow={beside}
                      />
                    </span>
                  );
                })}
              </ClampedText>
            ) : null}
          </div>
        ) : null}
      </section>
    </TooltipProvider>
  );
}

export { RunBlockCard };
