import { ChevronRightIcon } from "@radix-ui/react-icons";
import { useLayoutEffect, useRef } from "react";
import type { ActionsApiResponse } from "@/api/types";
import { CopyButton } from "@/components/CopyButton";
import { cn } from "@/util/utils";
import type { WorkflowBlockType } from "../../types/workflowTypes";
import { StatusDot } from "../../workflowRun/StatusDot";
import { ActionPicture } from "./ActionPicture";
import { actionShot, isLast } from "./pictureCrop";
import { actionWords, type ActionWords } from "./actionWords";
import type { BlockInPane } from "./BlockResultViews";
import { useSelectTimelineBlock } from "./useSelectTimelineBlock";

const NAV_BUTTON =
  "inline-flex size-7 items-center justify-center rounded-md hover:bg-slate-elevation3 hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring disabled:pointer-events-none disabled:opacity-40 max-md:size-11";

function ActionNavigation({
  block,
  actions,
  index,
  onReturn,
}: {
  block: BlockInPane["block"];
  actions: ActionsApiResponse[];
  index: number;
  onReturn: (id: string) => void;
}) {
  const select = useSelectTimelineBlock();
  const previous = useRef<HTMLButtonElement>(null);
  const next = useRef<HTMLButtonElement>(null);
  const pending = useRef<number | null>(null);
  useLayoutEffect(() => {
    if (pending.current !== index) return;
    pending.current = null;
    if (index === 0) next.current?.focus();
    if (index === actions.length - 1) previous.current?.focus();
  }, [index, actions.length]);
  function go(to: number) {
    const action = actions[to];
    if (!action) return;
    pending.current = to;
    select(block, action.action_id);
  }
  return (
    <nav
      aria-label="Actions"
      className="flex shrink-0 items-center gap-2 text-sm text-muted-foreground max-md:-my-2 max-md:gap-0"
      onKeyDown={(event) => {
        if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
        event.preventDefault();
        event.stopPropagation();
        go(index + (event.key === "ArrowLeft" ? -1 : 1));
      }}
    >
      <button
        type="button"
        ref={previous}
        className={cn(NAV_BUTTON, "-ml-2.5 max-md:-ml-3.5")}
        disabled={index === 0}
        aria-label="Previous action"
        title="Previous action"
        onClick={() => go(index - 1)}
      >
        <ChevronRightIcon className="size-4 rotate-180" />
      </button>
      <span className="tabular-nums" aria-live="polite">
        {index + 1} of {actions.length}
      </span>
      <button
        type="button"
        ref={next}
        className={NAV_BUTTON}
        disabled={index === actions.length - 1}
        aria-label="Next action"
        title="Next action"
        onClick={() => go(index + 1)}
      >
        <ChevronRightIcon className="size-4" />
      </button>
      <button
        type="button"
        className={cn(NAV_BUTTON, "-mr-2 ml-auto w-auto px-2 max-md:w-auto")}
        onClick={() => {
          const current = actions[index];
          if (current) onReturn(current.action_id);
          select(block);
        }}
      >
        All actions
      </button>
    </nav>
  );
}

function TitleText({
  text,
  copy,
  strong,
}: {
  text: string;
  copy?: string | null;
  strong?: boolean;
}) {
  const Tag = strong ? "strong" : "span";
  const style = strong ? "font-semibold text-foreground" : undefined;
  if (!copy) return <Tag className={style}>{text}</Tag>;
  const last = text.trimEnd().search(/\S+$/);
  return (
    <>
      <Tag className={style}>{text.slice(0, last)}</Tag>
      <span className="inline-flex max-w-full items-center align-baseline">
        <Tag className={cn("min-w-0 break-words", style)}>
          {text.slice(last)}
        </Tag>
        <CopyButton
          value={copy}
          ariaLabel="Copy typed value"
          className="ml-1 size-7 shrink-0 text-muted-foreground hover:text-foreground max-md:size-10"
        />
      </span>
    </>
  );
}

function ActionTitle({ words }: { words: ActionWords }) {
  const {
    verb,
    value,
    copy,
    fieldPhrase,
    fieldName,
    fallback,
    preposition,
    error,
    reason,
    leadWithReason,
    indicator,
  } = words;
  const field = fieldName ?? fieldPhrase;
  const prominent = leadWithReason && !!reason;
  const quietClick = words.click && prominent;
  return (
    <div className="shrink-0 space-y-3">
      <div className="flex items-start gap-2">
        {indicator && (
          <span
            className={cn(
              "shrink-0",
              quietClick ? "mt-0.5" : "mt-1 [&_svg]:size-5",
            )}
          >
            <StatusDot status={indicator} isFinalized />
          </span>
        )}
        <h2
          className={cn(
            "min-w-0 whitespace-pre-wrap break-words text-muted-foreground",
            quietClick ? "text-sm" : "text-xl leading-relaxed",
          )}
        >
          {words.sentence ?? verb}
          {words.code && " " + fallback}
          {value ? (
            <>
              {words.sentence ? ": " : " "}
              <TitleText text={value} strong copy={field ? null : copy} />
            </>
          ) : (
            !words.sentence && fallback && " " + fallback
          )}
          {words.captchaTime && " for " + words.captchaTime}
          {field && (
            <>
              {" "}
              {preposition}{" "}
              <TitleText text={field} strong={!!fieldName} copy={copy} />
            </>
          )}
        </h2>
      </div>
      {error && (!prominent || error !== reason) && (
        <p className="whitespace-pre-wrap break-words">{error}</p>
      )}
      {reason && (prominent || reason !== error) && (
        <p
          className={cn(
            "max-w-prose whitespace-pre-wrap break-words",
            prominent
              ? "text-xl leading-relaxed"
              : "text-sm text-muted-foreground",
          )}
        >
          {reason}
        </p>
      )}
    </div>
  );
}

// These concern the page as a whole, not a place on it, so its upper part says enough.
const PAGE_ACTIONS = [
  "goto_url",
  "reload_page",
  "go_back",
  "go_forward",
  "new_tab",
  "switch_tab",
  "wait",
  "complete",
];

const CLICK_RATIO = 2.4;
const TICKED = ["checkbox", "radio", "switch"];

// Several actions can share one picture. A row without a picture's id is looked up by its step.
function actionBefore(actions: ActionsApiResponse[], index: number) {
  const own = actions[index]?.screenshot_artifact_id;
  return actions
    .slice(0, Math.max(0, index))
    .reverse()
    .find(({ screenshot_artifact_id: id }) => !id || id !== own);
}

function ActionPictures({
  action,
  previous,
  blockId,
  last,
  running,
  words,
}: {
  action: ActionsApiResponse;
  previous?: ActionsApiResponse;
  blockId: string;
  last: boolean;
  running: boolean;
  words: ActionWords;
}) {
  const { click, failed, skipped } = words;
  const cropPage =
    !failed && !skipped && PAGE_ACTIONS.includes(action.action_type);
  if (cropPage || (click && skipped)) {
    return (
      <ActionPicture
        cropPage={cropPage}
        selection={actionShot(
          action,
          blockId,
          !action.screenshot_artifact_id,
          last,
        )}
        label="Show the whole page"
        running={running}
      />
    );
  }
  const beforeLabel = failed
    ? "Show the whole page before"
    : "Show the whole page before the click";
  const afterHeading = failed ? "The page afterwards" : "After the click";
  const afterLabel = failed
    ? "Show the whole page afterwards"
    : "Show the whole page after the click";
  const target = action.target_box && action.target_screenshot_artifact_id;
  // Both pictures show the same part of the page, so that the tick is in the second one.
  const ticked = target && TICKED.includes(words.kind ?? "");
  const after = (
    <ActionPicture
      ratio={ticked ? CLICK_RATIO : undefined}
      actions={
        ticked
          ? [
              {
                ...action,
                target_screenshot_artifact_id: action.screenshot_artifact_id,
              },
            ]
          : undefined
      }
      framed={false}
      selection={actionShot(action, blockId, false, last)}
      heading={click ? afterHeading : undefined}
      label={click ? afterLabel : "Show the whole page"}
      running={running}
    />
  );
  const before =
    click && previous ? (
      <ActionPicture
        selection={actionShot(previous, blockId)}
        heading={failed ? "The page before" : "Before the click"}
        label={beforeLabel}
        running={running}
        fallback={<></>}
      />
    ) : null;
  return (
    <>
      {target ? (
        <ActionPicture
          ratio={click ? CLICK_RATIO : undefined}
          actions={[action]}
          selection={actionShot(action, blockId, true)}
          label={click ? beforeLabel : "Show the whole page"}
          running={running}
          fallback={click ? (before ?? <></>) : after}
        />
      ) : (
        before
      )}
      {(!target || click) && after}
    </>
  );
}

export function ActionDetail({
  action,
  blockType,
  blockId,
  last,
  running,
  previous,
}: {
  action: ActionsApiResponse;
  blockType: WorkflowBlockType;
  blockId: string;
  last: boolean;
  running: boolean;
  previous?: ActionsApiResponse;
}) {
  const words = actionWords(action, blockType);
  return (
    <>
      <ActionTitle words={words} />
      <ActionPictures
        action={action}
        previous={previous}
        blockId={blockId}
        last={last}
        running={running}
        words={words}
      />
    </>
  );
}

export function ActionResult({
  result,
  onReturn,
}: {
  result: BlockInPane;
  onReturn: (id: string) => void;
}) {
  const { block, action } = result;
  const pane = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    if (pane.current) pane.current.scrollTop = 0;
  }, [action?.action_id]);
  if (!action) return null;
  const actions = [...(block.actions ?? [])].reverse();
  const index = actions.findIndex(
    (item) => item.action_id === action.action_id,
  );
  return (
    <div
      ref={pane}
      className="flex size-full min-w-0 flex-col gap-7 overflow-y-auto overflow-x-hidden p-6 text-foreground"
    >
      <ActionNavigation
        block={block}
        actions={actions}
        index={index}
        onReturn={onReturn}
      />
      <ActionDetail
        key={action.action_id}
        action={action}
        blockType={block.block_type}
        previous={actionBefore(actions, index)}
        blockId={block.workflow_run_block_id}
        last={isLast(action, block.actions ?? [])}
        running={!result.runOver}
      />
    </div>
  );
}
